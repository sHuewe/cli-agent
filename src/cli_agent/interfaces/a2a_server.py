"""Experimental stateless A2A 1.0 JSON-RPC server for the existing runtime.

The client supplies only text. All capabilities, policy, context and approvals
are selected by the operator at startup. No browser/session API is exposed.
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import ipaddress
import json
import re
import ssl
import tomllib
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from cli_agent import __version__
from cli_agent.context.file_context import is_local_agent_command
from cli_agent.platform.execution import (
    ExecutionDependencies, OneShotRunOptions, build_preapproval_callback, run_once,
)
from cli_agent.security.filesystem_security import read_bounded_regular_file
from cli_agent.security.tls import normalize_tls_host
from cli_agent.settings.admin_config import load_admin_config

PROTOCOL_VERSION = "1.0"
RPC_PATH = "/a2a"
CARD_PATH = "/.well-known/agent-card.json"
MAX_REQUEST_BYTES = 262_144
MAX_PROMPT_BYTES = 64_000
MAX_ANSWER_BYTES = 1_000_000
MAX_CARD_BYTES = 65_536
MAX_PARTS = 32
BODY_TIMEOUT = 15


class RpcError(ValueError):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _integer(value: str, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Expected an integer.") from None
    if not minimum <= number <= maximum:
        raise argparse.ArgumentTypeError(f"Expected a value in [{minimum}, {maximum}].")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli-agent-a2a-server",
        description="Experimental stateless A2A 1.0 server (text only, HTTPS by default).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--model")
    access = parser.add_mutually_exclusive_group()
    access.add_argument("--with-os-read", action="store_const", const="read", dest="os_access")
    access.add_argument("--with-os-write", action="store_const", const="write", dest="os_access")
    parser.add_argument("--with-mcp", action="append", default=[], metavar="NAME")
    parser.add_argument("--with-data", action="store_true")
    parser.add_argument("--exclude-path", action="append", type=Path, default=[])
    parser.add_argument("--skill", action="append", default=[], metavar="NAME")
    parser.add_argument("--add-web-context", action="append", default=[], metavar="URL")
    parser.add_argument("--context-file", "--add-file-context", dest="context_files",
                        action="append", type=Path, default=[], metavar="FILE")
    parser.add_argument("--approve-tool", action="append", default=[], metavar="TOOL",
                        help="Preapprove one exact tool name for every request in this process.")
    parser.add_argument("--card", required=True, type=Path, help="Local agent-card.toml.")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Bind IP address; default loopback. Non-loopback requires --public-url.")
    parser.add_argument("--port", type=lambda value: _integer(value, 1, 65535), default=8443)
    parser.add_argument("--public-url", help="Advertised endpoint, ending in /a2a (HTTPS by default).")
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    parser.add_argument("--allow-insecure-localhost", action="store_true",
                        help="Use HTTP only on 127.0.0.1 or ::1.")
    authentication = parser.add_mutually_exclusive_group(required=True)
    authentication.add_argument("--token-file", type=Path,
                                help="Dedicated high-entropy bearer token outside the workspace.")
    authentication.add_argument("--no-auth", action="store_true",
                                help="Explicitly allow unauthenticated local development on literal loopback only.")
    parser.add_argument("--request-timeout", type=lambda value: _integer(value, 1, 3600),
                        default=600, help="Maximum execution time in seconds, excluding cleanup.")
    return parser


def _public_url(args: argparse.Namespace) -> str:
    try:
        address = ipaddress.ip_address(args.host)
        if "%" in args.host:
            raise ValueError
        if not address.is_loopback and not args.public_url:
            raise ValueError
        insecure = getattr(args, "allow_insecure_localhost", False)
        local_only = insecure or getattr(args, "no_auth", False)
        if local_only and str(address) not in {"127.0.0.1", "::1"}:
            raise ValueError
        scheme = "http" if insecure else "https"
        default_port = 80 if insecure else 443
        default_host = f"[{address}]" if address.version == 6 else str(address)
        url = args.public_url or f"{scheme}://{default_host}:{args.port}{RPC_PATH}"
        if len(url) > 2048 or any(ord(char) <= 32 or ord(char) >= 127 for char in url):
            raise ValueError
        target = urlsplit(url)
        if (target.scheme != scheme or not target.hostname or target.path != RPC_PATH
                or target.username is not None or target.password is not None
                or any(char in url for char in "?#\\")
                or (target.port or default_port) != args.port or target.port == 0):
            raise ValueError
        host = normalize_tls_host(target.hostname)
        if host != target.hostname:
            raise ValueError
        # A bind wildcard is not a routable advertised destination. Check
        # the parsed IP rather than its spelling (including expanded IPv6).
        try:
            advertised_ip = ipaddress.ip_address(host)
        except ValueError:
            pass  # Validated DNS hostname.
        else:
            if advertised_ip.is_unspecified:
                raise ValueError
        # Cleartext may only advertise the very same literal loopback address.
        if local_only and host != str(address):
            raise ValueError
        # Construct a canonical authority; never advertise an inbound Host header.
        authority = f"[{host}]" if ":" in host else host
        if args.port != default_port:
            authority += f":{args.port}"
        return f"{scheme}://{authority}{RPC_PATH}"
    except ValueError:
        raise ValueError("Use a literal bind IP and an HTTPS public URL ending in /a2a on the selected port, or explicitly enable HTTP on the same loopback IP.") from None


def _read_local(path: Path, limit: int) -> bytes:
    resolved = path.expanduser().resolve(strict=True)
    return read_bounded_regular_file(
        Path(resolved.anchor), str(Path(*resolved.parts[1:])), max_bytes=limit,
    )


def _secret_path(path: Path, workspace: Path) -> Path:
    resolved = path.expanduser().resolve(strict=True)
    if resolved.is_relative_to(workspace) or not resolved.is_file():
        raise ValueError("A2A credentials and TLS files must be regular files outside the workspace.")
    return resolved


def _read_token(path: Path) -> bytes:
    try:
        token = _read_local(path, 1024).decode("ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", token):
            raise ValueError
        return token.encode("ascii")
    except (OSError, ValueError):
        raise ValueError("Invalid A2A bearer token file.") from None


def _text(value: object, maximum: int = 4096) -> str:
    if (not isinstance(value, str) or not value.strip() or "\x00" in value
            or len(value) > maximum or len(value.encode("utf-8")) > maximum):
        raise ValueError("Invalid text value.")
    return value


def _strings(value: object, *, maximum: int = 32) -> list[str]:
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError("Invalid text list.")
    return [_text(item) for item in value]


def load_card(path: Path, url: str, *, authenticated: bool = True) -> dict:
    """Transform local descriptive TOML into the public A2A wire representation."""
    raw = tomllib.loads(_read_local(path, MAX_CARD_BYTES).decode("utf-8"))
    if set(raw) != {"agent", "skills"}:
        raise ValueError("Agent card requires [agent] and [[skills]].")
    agent, skills = raw["agent"], raw["skills"]
    if (not isinstance(agent, dict) or set(agent) - {"name", "description", "version"}
            or not {"name", "description"} <= set(agent)
            or not isinstance(skills, list) or not 1 <= len(skills) <= 32):
        raise ValueError("Invalid agent card.")
    seen = set()
    public_skills = []
    for skill in skills:
        if (not isinstance(skill, dict) or set(skill) - {"id", "name", "description", "tags", "examples"}
                or not {"id", "name", "description", "tags"} <= set(skill)):
            raise ValueError("Invalid A2A skill description.")
        identifier = _text(skill["id"], 128)
        if identifier in seen or not re.fullmatch(r"[A-Za-z0-9_.-]+", identifier):
            raise ValueError("Invalid or duplicate A2A skill ID.")
        seen.add(identifier)
        item = {"id": identifier, "name": _text(skill["name"]),
                "description": _text(skill["description"]), "tags": _strings(skill["tags"])}
        if "examples" in skill:
            item["examples"] = _strings(skill["examples"])
        public_skills.append(item)
    return {
        "name": _text(agent["name"]),
        "description": _text(agent["description"]),
        "version": _text(agent.get("version", __version__), 128),
        "supportedInterfaces": [{"url": url, "protocolBinding": "JSONRPC",
                                 "protocolVersion": PROTOCOL_VERSION}],
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        **({
            "securitySchemes": {"bearer": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}},
            "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
        } if authenticated else {}),
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": public_skills,
    }


def _unique_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON key.")
        value[key] = item
    return value


def _reject_constant(_value):
    raise ValueError("Invalid JSON constant.")


def _parse_json(raw: bytes) -> Any:
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs,
                      parse_constant=_reject_constant)


def _request_id(value: Any) -> Any:
    if value is None or type(value) is int and -(2**53) < value < 2**53:
        return value
    if isinstance(value, str) and len(value.encode("utf-8")) <= 256:
        return value
    raise ValueError("Invalid JSON-RPC ID.")


def _metadata(value: dict) -> None:
    if "metadata" in value and not isinstance(value["metadata"], dict):
        raise ValueError("Invalid metadata.")


def _prompt(params: Any) -> str:
    try:
        if not isinstance(params, dict) or set(params) - {"message", "configuration", "metadata", "tenant"}:
            raise ValueError
        _metadata(params)
        if params.get("tenant", "") != "":
            raise RpcError(-32602, "This server has no tenant routing.")
        message = params.get("message")
        if not isinstance(message, dict) or set(message) - {
            "messageId", "role", "parts", "contextId", "taskId", "referenceTaskIds",
            "metadata", "extensions",
        }:
            raise ValueError
        _metadata(message)
        _text(message.get("messageId"), 256)
        if message.get("role") != "ROLE_USER":
            raise ValueError
        if message.get("taskId") or message.get("referenceTaskIds"):
            raise RpcError(-32001, "Task not found.")
        if message.get("contextId") or message.get("extensions"):
            raise RpcError(-32004, "Sessions and extensions are not supported.")
        config = params.get("configuration", {})
        if not isinstance(config, dict) or set(config) - {
            "acceptedOutputModes", "historyLength", "returnImmediately", "taskPushNotificationConfig",
        }:
            raise ValueError
        if "taskPushNotificationConfig" in config:
            raise RpcError(-32003, "Push notifications are not supported.")
        if config.get("returnImmediately", False) is not False:
            raise RpcError(-32004, "Only blocking message responses are supported.")
        if "historyLength" in config and (
            type(config["historyLength"]) is not int or config["historyLength"] < 0
        ):
            raise ValueError
        modes = _strings(config.get("acceptedOutputModes", []))
        if modes and "text/plain" not in modes and "*/*" not in modes:
            raise RpcError(-32005, "Only text/plain output is supported.")
        parts = message.get("parts")
        if not isinstance(parts, list) or not 1 <= len(parts) <= MAX_PARTS:
            raise ValueError
        text = []
        for part in parts:
            if not isinstance(part, dict):
                raise ValueError
            if set(part) - {"text", "mediaType", "metadata"} or "text" not in part:
                raise RpcError(-32005, "Only text parts are supported.")
            _metadata(part)
            if part.get("mediaType", "text/plain") != "text/plain":
                raise RpcError(-32005, "Only text/plain input is supported.")
            text.append(_text(part["text"], MAX_PROMPT_BYTES))
        prompt = _text("\n".join(text), MAX_PROMPT_BYTES)
        if is_local_agent_command(prompt):
            raise RpcError(-32602, "Local agent commands are not available through A2A.")
        return prompt
    except RpcError:
        raise
    except (ValueError, TypeError):
        raise RpcError(-32602, "Invalid message parameters.") from None


def _rpc_error(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def create_app(card: dict, token: bytes | None, answer: Callable[[str], Awaitable[str]], *,
               request_timeout: int = 600):
    """Lazy ASGI imports keep the default installation independent of the extra."""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    endpoint = urlsplit(card["supportedInterfaces"][0]["url"])
    scheme = endpoint.scheme
    if scheme not in {"http", "https"} or (scheme == "http" and endpoint.hostname not in {"127.0.0.1", "::1"}):
        raise ValueError("Invalid A2A transport endpoint.")
    if token is None and endpoint.hostname not in {"127.0.0.1", "::1"}:
        raise ValueError("Unauthenticated A2A is restricted to literal loopback.")
    if token is not None and not token:
        raise ValueError("Empty A2A bearer token.")
    default_port = 80 if scheme == "http" else 443
    authority = endpoint.netloc.lower()
    hosts = {authority}
    if endpoint.port is None:
        hosts.add(authority + f":{default_port}")
    busy = False

    def trusted_request(request: Request) -> bool:
        host = request.headers.getlist("host")
        if scheme == "http" or token is None:
            # Defense in depth: the listener is loopback-only, and proxies
            # cannot supply a trusted peer address (proxy_headers=False).
            try:
                if request.client is None or not ipaddress.ip_address(request.client.host).is_loopback:
                    return False
            except ValueError:
                return False
        return (len(host) == 1 and host[0].lower() in hosts
                and request.url.scheme == scheme
                and not any(header in request.headers for header in
                            ("origin", "forwarded", "x-forwarded-host", "x-forwarded-proto")))

    def json_response(value: dict, status: int = 200, **headers: str):
        return JSONResponse(value, status_code=status, headers={"Cache-Control": "no-store", **headers})

    async def get_card(request: Request):
        if not trusted_request(request):
            return json_response({"error": "Disallowed request."}, 403)
        return json_response(card)

    async def rpc(request: Request):
        nonlocal busy
        if not trusted_request(request):
            return json_response({"error": "Disallowed request."}, 403)
        authorization = request.headers.getlist("authorization")
        if token is not None and (len(authorization) != 1
                or not hmac.compare_digest(authorization[0].encode("latin-1"), b"Bearer " + token)):
            return json_response({"error": "Authentication required."}, 401,
                                 **{"WWW-Authenticate": "Bearer"})
        if (request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
                or request.headers.get("content-encoding", "identity").lower() != "identity"):
            return json_response({"error": "Unsupported content type."}, 415)
        if busy:
            return json_response({"error": "Agent busy."}, 429, **{"Retry-After": "5"})
        busy = True
        request_id = None
        try:
            async def read_body():
                raw = bytearray()
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > MAX_REQUEST_BYTES:
                        raise RpcError(-32600, "Request exceeds size limit.")
                    raw.extend(chunk)
                return bytes(raw)

            try:
                raw = await asyncio.wait_for(read_body(), timeout=BODY_TIMEOUT)
                value = _parse_json(raw)
            except TimeoutError:
                return json_response({"error": "Request timed out."}, 408)
            except (ValueError, RecursionError) as exc:
                if isinstance(exc, RpcError):
                    return json_response(_rpc_error(None, exc.code, str(exc)))
                return json_response(_rpc_error(None, -32700, "Parse error."))

            if (not isinstance(value, dict) or value.get("jsonrpc") != "2.0"
                    or not isinstance(value.get("method"), str)
                    or set(value) - {"jsonrpc", "id", "method", "params"}):
                return json_response(_rpc_error(None, -32600, "Invalid request."))
            if "id" not in value:
                # Do not execute side-effecting JSON-RPC notifications.
                return Response(status_code=204)
            try:
                request_id = _request_id(value["id"])
            except (ValueError, UnicodeError):
                return json_response(_rpc_error(None, -32600, "Invalid request ID."))

            try:
                version = request.headers.getlist("a2a-version")
                query_versions = request.query_params.getlist("A2A-Version")
                if len(version) + len(query_versions) != 1 or (version + query_versions)[0] != PROTOCOL_VERSION:
                    raise RpcError(-32009, "Protocol version not supported. Use 1.0.")
                method = value["method"]
                if method in {"GetTask", "CancelTask"}:
                    raise RpcError(-32001, "Task not found.")
                if method == "ListTasks":
                    params = value.get("params", {})
                    if not isinstance(params, dict):
                        raise RpcError(-32602, "Invalid parameters.")
                    page_size = params.get("pageSize", 50)
                    if type(page_size) is not int or not 1 <= page_size <= 100:
                        raise RpcError(-32602, "Invalid page size.")
                    return json_response({"jsonrpc": "2.0", "id": request_id,
                                          "result": {"tasks": [], "totalSize": 0,
                                                     "pageSize": page_size, "nextPageToken": ""}})
                if method in {"CreateTaskPushNotificationConfig", "GetTaskPushNotificationConfig",
                              "ListTaskPushNotificationConfigs", "DeleteTaskPushNotificationConfig"}:
                    raise RpcError(-32003, "Push notifications are not supported.")
                if method in {"SendStreamingMessage", "SubscribeToTask", "GetExtendedAgentCard"}:
                    raise RpcError(-32004, "Operation not supported.")
                if method != "SendMessage":
                    raise RpcError(-32601, "Method not found.")
                prompt = _prompt(value.get("params"))
                try:
                    result = await asyncio.wait_for(answer(prompt), timeout=request_timeout)
                    result = _text(result, MAX_ANSWER_BYTES)
                except TimeoutError:
                    raise RpcError(-32603, "Agent execution timed out.") from None
                except Exception:
                    # No model, workspace, configuration or credential details
                    # are returned to the caller on internal failure.
                    raise RpcError(-32603, "Agent execution failed.") from None
                return json_response({"jsonrpc": "2.0", "id": request_id,
                    "result": {"message": {"messageId": str(uuid.uuid4()),
                                            "role": "ROLE_AGENT", "parts": [{"text": result}]}}})
            except RpcError as exc:
                return json_response(_rpc_error(request_id, exc.code, str(exc)))
        finally:
            busy = False

    return Starlette(routes=[
        Route(CARD_PATH, get_card, methods=["GET"]),
        Route(RPC_PATH, rpc, methods=["POST"]),
    ])


def execution_options(args: argparse.Namespace) -> OneShotRunOptions:
    workspace = args.workspace.expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("A2A workspace must exist.")
    return OneShotRunOptions(
        workspace=workspace, prompt="",
        config_file=args.config.expanduser().resolve() if args.config is not None else None,
        model=args.model, workspace_access=args.os_access, with_data=args.with_data,
        with_mcp=tuple(args.with_mcp), excluded_paths=tuple(args.exclude_path),
        context_files=tuple(args.context_files), add_web_context=tuple(args.add_web_context),
        initial_skills=tuple(args.skill),
        approval_callback=build_preapproval_callback(args.approve_tool, fallback=None),
    )


def build_server(args: argparse.Namespace):
    from cli_agent.security.audit import initialize_security_audit, record_security_event

    options = execution_options(args)
    # Mandatory system-wide admin policy, not a caller-controlled SDK override.
    policy = load_admin_config()
    url = _public_url(args)
    if args.allow_insecure_localhost:
        if args.tls_cert is not None or args.tls_key is not None:
            raise ValueError("Do not combine TLS files with --allow-insecure-localhost.")
        cert = key = None
    else:
        if args.tls_cert is None or args.tls_key is None:
            raise ValueError("HTTPS requires both --tls-cert and --tls-key.")
        cert = _secret_path(args.tls_cert, options.workspace)
        key = _secret_path(args.tls_key, options.workspace)
    no_auth = getattr(args, "no_auth", False)
    if no_auth:
        if args.token_file is not None:
            raise ValueError("Do not combine --no-auth with --token-file.")
        token = None
    else:
        if args.token_file is None:
            raise ValueError("A2A requires --token-file or explicit local --no-auth.")
        token_file = _secret_path(args.token_file, options.workspace)
        token = _read_token(token_file)
    card = load_card(args.card, url, authenticated=token is not None)
    dependencies = ExecutionDependencies(load_admin_config=lambda: policy)

    # Audit the authenticated delegation independently of the per-agent
    # audit events that run_once/prepare_agent already produce.
    class Gateway:
        pass

    gateway = Gateway()
    initialize_security_audit(gateway, policy)

    async def answer(prompt: str) -> str:
        record_security_event(gateway, "a2a_request", "started")
        try:
            result = await run_once(replace(options, prompt=prompt), dependencies=dependencies)
        except BaseException:
            record_security_event(gateway, "a2a_request", "failed")
            raise
        record_security_event(gateway, "a2a_request", "success")
        return result.answer

    app = create_app(card, token, answer, request_timeout=args.request_timeout)
    return app, cert, key


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        import uvicorn
        from starlette.applications import Starlette  # noqa: F401
    except ImportError:
        parser.exit(2, "Install shuewe-cli-agent[a2a] to use the A2A server.\n")
    try:
        app, cert, key = build_server(args)
        config = uvicorn.Config(
            app, host=args.host, port=args.port,
            ssl_certfile=str(cert) if cert is not None else None,
            ssl_keyfile=str(key) if key is not None else None,
            ssl_version=ssl.PROTOCOL_TLS_SERVER, proxy_headers=False, access_log=False,
            server_header=False, ws="none", limit_concurrency=16, timeout_keep_alive=5,
            timeout_graceful_shutdown=args.request_timeout + 20,
        )
        config.load()
        if config.ssl is not None:
            config.ssl.minimum_version = ssl.TLSVersion.TLSv1_2
    except Exception:
        parser.exit(2, "Cannot start A2A server: check operator configuration, admin policy, workspace, card, token and TLS files.\n")
    uvicorn.Server(config).run()


if __name__ == "__main__":
    main()
