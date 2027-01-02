"""Local authenticated HTTP and AG-UI routes; session lifecycle lives separately."""
from __future__ import annotations

from cli_agent.settings.config import knowledge_agent_options, vision_agent_options
from cli_agent.settings.project_config import agent_role_options

import argparse
import asyncio
import json
import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from cli_agent.interfaces.agent_api_sessions import (
    API_HOST, DEFAULT_PORT, MAX_SESSIONS, MAX_CONCURRENT_BROWSER_RUNS,
    MAX_PROMPT_BYTES, MAX_EVENTS_PER_RUN, REPLAY_EVENTS_PER_TOOL,
    REPLAY_LIFECYCLE_ALLOWANCE, MAX_JSON_BYTES, BROWSER_SSE_CONNECT_TIMEOUT,
    _artifact_thread_token, _artifact_thread_from_token,
    AgentRun, AgentSession, AgentApiService,
)

def create_app(service: AgentApiService, *, ui: dict[str, Any] | None = None) -> Any:
    """Create a loopback-only ASGI app. Browser mode shares the same API service."""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
    from starlette.routing import Route
    from starlette.middleware import Middleware
    from starlette.middleware.base import BaseHTTPMiddleware

    def error(status: int, message: str) -> JSONResponse:
        return JSONResponse({"error": message}, status_code=status)

    @asynccontextmanager
    async def lifespan(_app: Any):
        try:
            yield
        finally:
            await service.shutdown()

    @asynccontextmanager
    async def checked_json(request: Request, *, max_bytes: int = MAX_JSON_BYTES):
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise ValueError("Content-Type application/json erforderlich.")
        declared_length = request.headers.get("content-length")
        if declared_length is not None:
            try:
                length = int(declared_length)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header.") from exc
            if length < 0:
                raise ValueError("Invalid Content-Length header.")
            if length > max_bytes:
                raise ValueError("JSON request is too large.")

        # Content-Length is optional (for example with chunked encoding), and
        # client-provided length is not a trusted memory limit. Check the size
        # of each incoming chunk BEFORE appending it to the buffered JSON.
        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in request.stream():
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise ValueError("JSON request is too large.")
            chunks.append(chunk)
        raw = b"".join(chunks)
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("Invalid JSON.") from exc
        if not isinstance(value, dict):
            raise ValueError("A JSON object is required.")
        yield value

    @asynccontextmanager
    async def session_from(request: Request):
        session = service.sessions.get(request.path_params["session_id"])
        if session is None:
            raise KeyError("Session nicht gefunden.")
        yield session

    from cli_agent.interfaces.api_routes import build_api_handlers
    from cli_agent.interfaces.browser_routes import build_browser_handlers
    api = build_api_handlers(service, ui, error, checked_json)
    browser = build_browser_handlers(service, ui, error, checked_json) if ui is not None else {}

    async def health(_request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def authenticate(request: Request, call_next: Any) -> Response:
        # Reject rebinding / proxies even for public static assets.
        host = request.headers.get("host", "").split(":")[0].lower()
        if host != API_HOST or request.headers.get("x-forwarded-host") or request.headers.get("forwarded"):
            return error(403, "Disallowed host.")
        # Use the ASGI-decoded path; request.url.path may treat decoded # or
        # ? characters as URL delimiters and truncate the real path.
        path = request.scope["path"]
        origin = request.headers.get("origin")
        if ui is not None and (path in {"/", "/assets/app.css", "/assets/app.js", "/assets/i18n.js", "/assets/i18n/locales.json", "/assets/favicon.svg"} or path.startswith("/assets/i18n/") or path.startswith("/assets/themes/") or path.startswith("/assets/ui/")):
            if request.method != "GET" or origin is not None:
                return error(403, "Disallowed browser request.")
            return await call_next(request)
        header = request.headers.get("authorization", "")
        prefix = "Bearer "
        token = header[len(prefix):] if header.startswith(prefix) else ""
        browser = (
            ui is not None
            and secrets.compare_digest(token, ui["token"])
            and request.headers.get("x-cli-agent-browser") == "1"
            and ((origin is None or origin == ui["origin"])
                 if request.method in {"GET", "HEAD"}
                 else origin == ui["origin"])
            and (path.startswith("/ui/") or path.startswith("/sessions/")
                 or path.startswith("/ag-ui") or path.startswith("/threads/"))
        )
        if browser:
            if path.startswith("/threads/"):
                parts = path.split("/")
                thread_id = _artifact_thread_from_token(parts[2]) if len(parts) == 5 else None
                if (request.method != "GET" or thread_id is None
                        or parts[3] != "artifacts" or not parts[4]
                        or not ui["registry"].is_owner(
                            thread_id, request.headers.get("x-cli-agent-lease"))):
                    return error(403, "No valid tab lease for the download.")
            if path.startswith("/sessions/"):
                parts = path.split("/")
                if (len(parts) < 4 or request.method == "DELETE"
                        or not ui["registry"].is_owner(
                            parts[2], request.headers.get("x-cli-agent-lease"))):
                    return error(403, "No valid tab lease for this session.")
            return await call_next(request)
        if origin is not None:
            return error(403, "Browser-Origin nicht zugelassen.")
        if not token or not secrets.compare_digest(token, service.token):
            return error(401, "Authentifizierung erforderlich.")
        return await call_next(request)

    app = Starlette(
        routes=([
            Route("/health", health, methods=["GET"]),
            Route("/ag-ui", api["ag_ui_run"], methods=["POST"]),
            Route("/ag-ui/capabilities", api["ag_ui_capabilities"], methods=["GET"]),
            Route("/threads/{thread_id}/artifacts/{artifact_id}", api["download_artifact"], methods=["GET"]),
            Route("/threads/{thread_id:path}", api["delete_agui_thread"], methods=["DELETE"]),
            Route("/sessions", api["create_session"], methods=["POST"]),
            Route("/sessions/{session_id}", api["delete_session"], methods=["DELETE"]),
            Route("/sessions/{session_id}/context", api["context"], methods=["GET"]),
            Route("/sessions/{session_id}/working-context", api["working_context"], methods=["GET"]),
            Route("/sessions/{session_id}/reset", api["reset_history"], methods=["POST"]),
            Route("/sessions/{session_id}/usage", api["usage"], methods=["GET"]),
            Route("/sessions/{session_id}/context", api["update_context"], methods=["PATCH"]),
        ] + ([
            Route("/", browser["ui_index"], methods=["GET"]),
            Route("/assets/app.css", browser["ui_css"], methods=["GET"]),
            Route("/assets/themes/{theme}.css", browser["ui_theme_css"], methods=["GET"]),
            Route("/assets/ui/{name}.css", browser["ui_project_css"], methods=["GET"]),
            Route("/assets/ui/icon/{filename}", browser["ui_icon_image"], methods=["GET"]),
            Route("/assets/favicon.svg", browser["ui_favicon_svg"], methods=["GET"]),
            Route("/assets/app.js", browser["ui_js"], methods=["GET"]),
            Route("/assets/i18n.js", browser["ui_i18n"], methods=["GET"]),
            Route("/assets/i18n/locales.json", browser["ui_locales"], methods=["GET"]),
            Route("/assets/i18n/{locale}.json", browser["ui_locale"], methods=["GET"]),
            Route("/ui/bootstrap", browser["ui_bootstrap"], methods=["POST"]),
            Route("/ui/sessions", browser["ui_sessions"], methods=["GET"]),
            Route("/ui/sessions", browser["ui_session_new"], methods=["POST"]),
            Route("/ui/saved-sessions", browser["ui_saved_sessions"], methods=["GET"]),
            Route("/ui/saved-sessions", browser["ui_save_session"], methods=["POST"]),
            Route("/ui/saved-sessions/{snapshot_id}/load", browser["ui_load_saved_session"], methods=["POST"]),
            Route("/ui/saved-sessions/{snapshot_id}", browser["ui_delete_saved_session"], methods=["DELETE"]),
            Route("/ui/sessions/{session_id}/ticket", browser["ui_session_ticket"], methods=["POST"]),
            Route("/ui/sessions/{session_id}", browser["ui_session_delete"], methods=["DELETE"]),
            Route("/ui/release", browser["ui_release"], methods=["POST"]),
            Route("/ui/heartbeat", browser["ui_heartbeat"], methods=["POST"]),
            Route("/ui/reconnect/{session_id}/{run_id}", api["ui_reconnect_run"], methods=["GET"]),
            Route("/ui/render", browser["ui_render"], methods=["POST"]),
            Route("/ui/command", browser["ui_command"], methods=["POST"]),
            Route("/ui/sessions/{session_id}/evidences", browser["ui_evidences"], methods=["GET", "POST", "PATCH", "DELETE"]),
            Route("/ui/sessions/{session_id}/system-prompt", browser["ui_system_prompt"], methods=["GET", "PATCH"]),
        ] if ui is not None else [])),
        lifespan=lifespan,
        middleware=[Middleware(BaseHTTPMiddleware, dispatch=authenticate)],
    )
    return app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli-agent-api", description="Local-only Agent API")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--debug-trace", action="store_true", help="Record sensitive local session traces (requires admin grant).")
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--model", default=None)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    access = parser.add_mutually_exclusive_group()
    access.add_argument("--with-os-read", action="store_const", const="read", dest="os_access")
    access.add_argument("--with-os-write", action="store_const", const="write", dest="os_access")
    parser.add_argument("--with-mcp", action="append", default=[], metavar="NAME")
    parser.add_argument("--with-data", action="store_true")
    parser.add_argument("--exclude-path", action="append", type=Path, default=[])
    parser.add_argument("--approve-tool", action="append", default=[], metavar="TOOL", help="Pre-approve one exact exposed tool name for this process run; repeat for multiple tools.")
    return parser


def build_service(args: argparse.Namespace) -> AgentApiService:
    from cli_agent.settings.admin_config import load_admin_config
    from cli_agent.settings.config import McpServerConfig, default_config_file, load_config
    from cli_agent.platform.execution import (
        apply_workspace_access_override, apply_data_override,
        apply_named_mcp_overrides, build_preapproval_callback,
        resolve_excluded_paths,
    )
    from cli_agent.context.file_context import ContextFileCliAgent
    from cli_agent.models.model_factory import create_model_client
    from cli_agent.platform.os_operations import Workspace
    from cli_agent.platform.logging_setup import configure_logging

    if not 1 <= args.port <= 65535:
        raise ValueError("Port muss im Bereich 1–65535 liegen.")
    workspace = args.workspace.expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("Workspace existiert nicht.")
    if args.exclude_path and args.os_access not in {"read", "write"}:
        raise ValueError("--exclude-path requires OS access.")

    config_file = (args.config or default_config_file()).expanduser().resolve()
    from cli_agent.settings.project_config import read_project_system_prompt
    project_file = workspace / ".cli-agent" / "project.toml"
    config = (
        load_config(args.config, workspace=workspace)
        if project_file.exists() or project_file.is_symlink()
        else load_config(args.config)
    )
    project_system_prompt = read_project_system_prompt(
        workspace, getattr(config.agent, "system_prompt", None)
    )
    admin = load_admin_config()
    if args.model is not None:
        from dataclasses import replace
        config = replace(config, model=replace(config.model, model=args.model))
    exclusions = resolve_excluded_paths(workspace, tuple(args.exclude_path))
    config = apply_workspace_access_override(
        config, workspace_access=args.os_access, excluded_paths=exclusions
    )
    config = apply_data_override(
        config, enabled=args.with_data,
        workspace_access=args.os_access, excluded_paths=exclusions
    )
    config = apply_named_mcp_overrides(
        config, admin_config=admin, server_names=args.with_mcp,
        workspace_access=args.os_access, workspace=workspace,
    )
    configure_logging(config.logging)
    from cli_agent.settings.debug_policy import effective_trace_logging
    logging_config = effective_trace_logging(config.logging, admin, requested=getattr(args, "debug_trace", False))
    from cli_agent.platform.telemetry import configure_telemetry, effective_telemetry
    telemetry_config = effective_telemetry(config.telemetry, admin)
    configure_telemetry(telemetry_config)
    approval_workspace = None
    if args.os_access == "write":
        approval_workspace = Workspace.from_directory(
            workspace, McpServerConfig(name="os", config={"allow_write_files": True}),
            protected_paths=(config_file, *exclusions),
        )

    def factory(session: AgentSession):
        model_client = create_model_client(
            config.model, network=admin.network,
            credential_rules=admin.model_credentials,
        )
        agent = ContextFileCliAgent(
            workspace, model_client, config.mcp_servers,
            **vision_agent_options(config),
            logging_config=logging_config,
            agent_timezone=config.agent.timezone,
            mcp_tool_timeout=config.agent.mcp_tool_timeout,
            planning_enabled=config.agent.planning_enabled,
            max_planning_tool_calls=config.agent.max_planning_tool_calls,
            max_additional_knowledge_calls=config.agent.max_additional_knowledge_calls,
            system_prompt=project_system_prompt,
            **agent_role_options(workspace, config.agent),
            evidence_enabled=config.agent.evidence_enabled,
            sub_runs_enabled=config.agent.sub_runs_enabled,
            evidence_validation_enabled=config.agent.evidence_validation_enabled,
            config_file=config_file,
            network=admin.network,
            web_providers=admin.web.providers,
            mcp_policy=admin.mcp,
            **({"a2a_agents": config.a2a_agents, "a2a_credentials": admin.a2a_credentials}
               if getattr(config, "a2a_agents", ()) else {}),
            approval_callback=build_preapproval_callback(
                getattr(args, "approve_tool", ()) or (),
                fallback=session.approve,
            ),
            user_message_callback=session.broker.show_mcp_user_message,
            **knowledge_agent_options(config),
            model_credential_rules=admin.model_credentials,
            workspace_access=args.os_access,
            **({"sandbox_policy": admin.sandbox} if getattr(getattr(admin, "sandbox", None), "enabled", False) else {}),
            **({"skills": config.skills} if getattr(getattr(config, "skills", None), "enabled", False) else {}),
        )
        agent.telemetry_config = telemetry_config
        from cli_agent.security.audit import initialize_security_audit

        initialize_security_audit(agent, admin)
        agent.event_callback = session.on_agent_event
        session.broker.set_event_sender(session._send_user_message)
        return agent

    from cli_agent.interfaces.session_persistence import SessionPersistence
    return AgentApiService(factory, approval_workspace=approval_workspace,
                           session_storage=SessionPersistence(workspace),
                           vision_enabled=bool(getattr(getattr(config, "vision", None), "enabled", False)))


def main() -> None:
    import uvicorn
    args = build_parser().parse_args()
    service = build_service(args)
    # Service managers and desktop integrations often pipe stdout. Explicitly
    # flush before Uvicorn blocks so clients can read the API credential.
    print(f"cli-agent-api: http://{API_HOST}:{args.port} (nur localhost)", flush=True)
    print(f"Bearer-Token: {service.token}", flush=True)
    uvicorn.run(
        create_app(service), host=API_HOST, port=args.port,
        proxy_headers=False, access_log=False, server_header=False,
    )
