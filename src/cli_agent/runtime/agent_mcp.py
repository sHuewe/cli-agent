from __future__ import annotations

from cli_agent.runtime.debug_trace import DebugTrace, trace_event

from cli_agent.security.audit import record_security_event

import json
import logging
import os
import tempfile
from pathlib import Path
from contextlib import AsyncExitStack
from typing import Any, Self

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from cli_agent.security.mcp_diagnostics import install_managed_mcp_diagnostics
from cli_agent.security.mcp_path_policy import write_path_policy
from cli_agent.context.agent_knowledge import EXPECTED_KNOWLEDGE_TOOLS
from cli_agent.settings.knowledge_defaults import DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS
from cli_agent.state.agent_types import EffectToolSession, ServerConfig, ToolRoute, _RuntimeMcpServerConfig
from cli_agent.settings.config import McpServerConfig
from cli_agent.settings.admin_config import resolve_trusted_stdio_command
from cli_agent.security.mcp_limits import (
    MCP_INITIALIZE_TIMEOUT_SECONDS,
    MCP_LIST_TOOLS_TIMEOUT_SECONDS,
    await_mcp_operation,
)
from cli_agent.security.tool_names import is_reserved_internal_tool_name
from cli_agent.security.mcp_schema_guard import validate_mcp_server_metadata_async
from cli_agent.security.network_policy import validate_http_url
from cli_agent.security.tls import create_tls_context
from cli_agent.platform.workspace_access import (
    WORKSPACE_ACCESS_ENV,
    WORKSPACE_DIRECTORY_ENV,
    is_reserved_workspace_environment_name,
    workspace_access_allows,
)

def _stdio_error_stream(stack: AsyncExitStack):
    """Discard untrusted subprocess stderr without persisting it locally.

    The OS null device also supplies the real descriptor needed by Windows
    subprocesses and notebook hosts with non-file stderr streams.
    """
    return stack.enter_context(open(os.devnull, "w", encoding="utf-8"))


logger = logging.getLogger("cli_agent.runtime.agent_mcp")

# Notification delivery is best-effort and must not delay a cancelled run.
MCP_CANCEL_NOTIFY_TIMEOUT_SECONDS = 0.5


class CancellableClientSession(ClientSession):
    """Send MCP cancellation notifications for locally cancelled requests.

    The upstream SDK's send_request() drops its response waiter on cancellation
    but does not inform the server. Capture the ID before calling the base
    method (which assigns it synchronously before its first await).
    This is best-effort: remote MCP servers may ignore cancellations.
    """

    async def send_request(self, request, result_type, request_read_timeout_seconds=None,
                           metadata=None, progress_callback=None):
        import asyncio
        from mcp import types

        request_id = self._request_id
        try:
            return await super().send_request(
                request, result_type,
                request_read_timeout_seconds=request_read_timeout_seconds,
                metadata=metadata, progress_callback=progress_callback,
            )
        except asyncio.CancelledError:
            import anyio
            with anyio.move_on_after(MCP_CANCEL_NOTIFY_TIMEOUT_SECONDS, shield=True) as scope:
                try:
                    await self.send_notification(
                        types.ClientNotification(types.CancelledNotification(
                            params=types.CancelledNotificationParams(
                                requestId=request_id,
                                reason="Agent run was cancelled",
                            )
                        )),
                        related_request_id=request_id,
                    )
                except Exception as exc:
                    logger.warning(
                        "mcp_cancel_notification_failed request_id=%s error_type=%s",
                        request_id, type(exc).__name__,
                    )
            if scope.cancel_called:
                logger.warning("mcp_cancel_notification_timeout request_id=%s", request_id)
            raise



class McpLifecycleMixin:
    async def set_server_enabled(self, server_name: str, *, enabled: bool) -> bool:
        if server_name not in self._server_configs and server_name not in self._sessions:
            raise ValueError(f"Unbekannter MCP-Server: {server_name}")
        was_enabled = server_name in self._active_servers
        if enabled:
            if not was_enabled:
                server_config = self._server_configs.get(server_name)
                # The in-process knowledge reentry adapter has no stdio/HTTP
                # connection to restart. Its route remains registered while
                # disabled; only the active-server flag needs to change.
                if server_name == "python" and getattr(server_config, "transport", "") == "python":
                    pass
                elif server_name == "image_extraction" and getattr(server_config, "built_in", False):
                    pass
                elif server_name == "knowledge_reentry":
                    if (
                        server_config is None
                        or not getattr(server_config, "built_in", False)
                        or "knowledge_reentry__request_additional_knowledge" not in self._tool_routes
                    ):
                        raise RuntimeError("Internal Knowledge reentry adapter is unavailable.")
                elif server_config is not None and self._exit_stack is not None:
                    started = await self._start_server(server_config, self._exit_stack)
                    if started is False:
                        return False
                self._active_servers.add(server_name)
        elif was_enabled:
            self._active_servers.discard(server_name)
            if server_name == "python" and getattr(self._server_configs.get(server_name), "transport", "") == "python":
                # Local SDK tools do not own an MCP transport.
                pass
            server_stack = self._server_stacks.pop(server_name, None)
            if server_stack is not None:
                # A later discovery can return a different contract under the
                # same tool name. Interactive grants cannot cross that boundary.
                self._session_approved_tools.difference_update(
                    name for name, route in self._tool_routes.items()
                    if route[2].name == server_name
                )
                try:
                    await server_stack.aclose()
                finally:
                    self._sessions.pop(server_name, None)
                    self._server_tools.pop(server_name, None)
                    self._server_instructions.pop(server_name, None)
                    self._server_untrusted_instructions.pop(server_name, None)
                    self._tool_routes = {name: route for name, route in self._tool_routes.items() if route[2].name != server_name}
        messages = getattr(self, "messages", None)
        if isinstance(messages, list) and messages and isinstance(messages[0], dict) and messages[0].get("role") == "system":
            messages[0]["content"] = self._build_system_prompt()
        logger.info("mcp_server_enabled name=%s enabled=%s", server_name, enabled)
        return was_enabled != enabled

    async def enable_server(self, server_name: str) -> bool:
        return await self.set_server_enabled(server_name, enabled=True)

    async def disable_server(self, server_name: str) -> bool:
        return await self.set_server_enabled(server_name, enabled=False)

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        if exc_type is not None:
            trace_event(self, "session.error", error_type=exc_type.__name__)
        await self.close()

    async def start(self) -> None:
        if self._exit_stack is not None:
            return
        self._session_approved_tools.clear()
        if getattr(self.logging_config, "debug_trace", False) is True:
            self._debug_trace = DebugTrace(self.workspace_directory)
            trace_event(self, "session.started", flow_step=getattr(self, "trace_step", None))
        stack = AsyncExitStack()
        await stack.__aenter__()
        try:
            for server_config in self.mcp_servers:
                selected = getattr(getattr(self, "_knowledge_config", None), "mcp_servers", ())
                if not getattr(server_config, "main_enabled", True) and server_config.name not in selected:
                    self._server_configs[server_config.name] = server_config
                    continue
                started = await self._start_server(server_config, stack)
                if started is not False:
                    self._active_servers.add(server_config.name)
            if self._okf_options is not None:
                await self._start_knowledge_server(stack)
            if self._vector_config is not None:
                await self._start_vector_knowledge()
            if (self._knowledge_session is not None or self._vector_session is not None
                    or getattr(self, "_knowledge_config", None) is not None):
                self._register_knowledge_reentry_tool()
            if getattr(self, "vision_enabled", False):
                self._register_image_reentry_tool()
            from cli_agent.runtime.a2a_client import discover_clients
            for client in getattr(self, "_a2a_clients", {}).values():
                client.description = None
            await discover_clients(self)
            self.history = []
            system_prompt = self._build_system_prompt()
            if getattr(self, "_debug_trace", None) is not None:
                trace_event(self, "session.ready", system_prompt=system_prompt, tools=self._model_tools())
            self._exit_stack = stack
        except BaseException as exc:
            self._session_approved_tools.clear()
            trace_event(self, "session.start_failed", error_type=type(exc).__name__)
            if getattr(self, "_debug_trace", None) is not None:
                self._debug_trace.close()
            await stack.aclose()
            self._sessions.clear(); self._server_stacks.clear(); self._server_configs.clear(); self._tool_routes.clear(); self._server_tools.clear(); self._server_instructions.clear(); self._server_untrusted_instructions.clear(); self._active_servers.clear()
            if self._vector_session is not None:
                self._vector_session.close()
                self._vector_session = None
            self._knowledge_session = None; self._knowledge_tools.clear(); self._knowledge_routes.clear(); self._knowledge_instructions = None; self.history.clear()
            raise

    def _resolve_external_stdio_server(self, server_config: ServerConfig) -> ServerConfig:
        if getattr(server_config, "built_in", False) or server_config.transport != "stdio":
            return server_config
        trusted = next(
            (
                item
                for item in self.mcp_policy.trusted_servers
                if item.name == server_config.name and item.transport == "stdio"
            ),
            None,
        )
        if trusted is None:
            raise PermissionError(
                f"Der externe stdio-MCP-Server {server_config.name!r} ist nicht in "
                "[[mcp.trusted_servers]] der maschinenweiten Admin-Policy definiert."
            )
        return McpServerConfig(
            name=trusted.name,
            transport="stdio",
            command=trusted.command,
            args=trusted.args,
            env=dict(trusted.env),
            required_workspace_access=trusted.required_workspace_access,
            main_enabled=getattr(server_config, "main_enabled", True),
        )

    async def _start_server(self, server_config: ServerConfig, parent_stack: AsyncExitStack) -> bool:
        server_config = self._resolve_external_stdio_server(server_config)
        required_access = getattr(
            server_config,
            "required_workspace_access",
            "none",
        )
        if not workspace_access_allows(self.workspace_access, required_access):
            self._server_configs[server_config.name] = server_config
            record_security_event(self, "mcp_connection", "blocked", identifier=server_config.name)
            logger.info(
                "mcp_server_workspace_access_blocked name=%s required=%s granted=%s",
                server_config.name,
                required_access,
                self.workspace_access,
            )
            return False
        if server_config.name in self._sessions:
            raise RuntimeError(f"MCP-Server bereits verbunden: {server_config.name}")
        server_stack = AsyncExitStack(); await server_stack.__aenter__()
        try:
            session, instructions = await self._connect_server(server_stack, server_config)
            listed = await await_mcp_operation(
                session.list_tools(),
                timeout_seconds=MCP_LIST_TOOLS_TIMEOUT_SECONDS,
                operation=f"MCP-Server {server_config.name!r}: list_tools",
            )
            await validate_mcp_server_metadata_async(
                server_name=server_config.name,
                instructions=instructions,
                tools=list(listed.tools),
            )
            native_names: set[str] = set()
            tool_names: list[str] = []; server_tools: list[dict[str, Any]] = []; routes: dict[str, ToolRoute] = {}; identities: dict[str, tuple[str, str]] = {}
            for tool in listed.tools:
                if tool.name in native_names:
                    raise RuntimeError(f"MCP server {server_config.name!r} offers duplicate tool name {tool.name!r}.")
                native_names.add(tool.name)
                if (server_config.name == "os" and getattr(server_config, "built_in", False)
                        and tool.name == "analyze_image" and getattr(self, "_vision_explicit", False)
                        and not getattr(self, "vision_enabled", False)):
                    continue
                exposed_name = f"{server_config.name}__{tool.name}"
                # This name is handled inside the main model loop, not by
                # MCP routing. Reject any MCP spelling that would shadow it
                # before committing routes, tool definitions or identity state.
                if is_reserved_internal_tool_name(exposed_name):
                    raise RuntimeError(
                        f"MCP tool name {exposed_name!r} is reserved for an "
                        "internal agent tool."
                    )
                identity = (server_config.name, tool.name)
                known_identity = self._tool_identities.get(exposed_name)
                if known_identity is not None and known_identity != identity:
                    raise RuntimeError(
                        f"MCP tool name {exposed_name!r} was already "
                        f"used for {known_identity[0]!r}/{known_identity[1]!r} "
                        f"and cannot be reused for {identity[0]!r}/{identity[1]!r} "
                        "."
                    )
                if exposed_name in self._tool_routes:
                    raise RuntimeError(f"Duplicate tool name: {exposed_name}")
                identities[exposed_name] = identity
                routes[exposed_name] = (session, tool.name, server_config)
                server_tools.append({"type": "function", "function": {"name": exposed_name, "description": f"MCP-Server {server_config.name}: {tool.description or ''}", "parameters": tool.inputSchema}})
                tool_names.append(exposed_name)
        except BaseException:
            record_security_event(self, "mcp_connection", "failed", identifier=server_config.name)
            await server_stack.aclose(); raise
        self._tool_identities.update(identities)
        self._sessions[server_config.name] = session; self._server_stacks[server_config.name] = server_stack; self._server_configs[server_config.name] = server_config; self._server_tools[server_config.name] = server_tools; self._tool_routes.update(routes)
        if instructions and self._instructions_are_trusted(server_config):
            self._server_instructions[server_config.name] = instructions
        elif instructions:
            self._server_untrusted_instructions[server_config.name] = instructions
            logger.info("mcp_server_instructions_untrusted name=%s", server_config.name)
        parent_stack.push_async_callback(server_stack.aclose)
        record_security_event(self, "mcp_connection", "connected", identifier=server_config.name)
        logger.info("mcp_server_connected name=%s transport=%s tools=%s", server_config.name, server_config.transport, json.dumps(tool_names, ensure_ascii=False))
        return True

    async def _start_knowledge_server(self, stack: AsyncExitStack) -> None:
        options = self._okf_options
        if options is None: return
        from cli_agent.security.local_sources import resolve_local_source
        # Revalidate before starting/restarting the worker, even for an
        # optional source: a forbidden destination is not ordinary absence.
        resolve_local_source(options.repository)
        if not options.repository.is_dir():
            error = ValueError(f"Konfiguriertes OKF-Repository existiert nicht oder kein Verzeichnis: {options.repository}")
            if options.required: raise error
            logger.error("knowledge_server_disabled reason=%s", error); return
        # The embeddable SDK can supply its project configuration purely in
        # Python. It must not force the OKF subprocess to load a machine-local
        # config file; the runtime already resolved its effective options.
        config_args = (
            ("--sdk-configless",)
            if getattr(self, "_sdk_configless", False)
            else ("--config-file", str(self.config_file))
        )
        server_config = _RuntimeMcpServerConfig(
            name="okf",
            command="{python}",
            args=(
                "-m", "cli_agent.okf_mcp_server.server",
                "--project-directory", str(options.repository),
                "--max-read-bytes", str(options.max_read_bytes),
                "--max-index-entries", str(options.max_index_entries),
                *config_args,
            ),
            compress_result=True,
            compress_min_chars=options.compress_min_chars,
        )
        knowledge_stack = AsyncExitStack(); await knowledge_stack.__aenter__()
        try:
            session, instructions = await self._connect_server(knowledge_stack, server_config)
            listed = await await_mcp_operation(
                session.list_tools(),
                timeout_seconds=MCP_LIST_TOOLS_TIMEOUT_SECONDS,
                operation=f"MCP-Server {server_config.name!r}: list_tools",
            )
            await validate_mcp_server_metadata_async(
                server_name=server_config.name,
                instructions=instructions,
                tools=list(listed.tools),
            )
            available_names = {tool.name for tool in listed.tools}
            if available_names != EXPECTED_KNOWLEDGE_TOOLS:
                raise RuntimeError(f"Der OKF-MCP-Server muss exakt die Tools {sorted(EXPECTED_KNOWLEDGE_TOOLS)} anbieten; erhalten: {sorted(available_names)}.")
            knowledge_tools: list[dict[str, Any]] = []; knowledge_routes: dict[str, ToolRoute] = {}
            for tool in listed.tools:
                exposed_name = f"okf__{tool.name}"; knowledge_routes[exposed_name] = (session, tool.name, server_config)
                knowledge_tools.append({"type": "function", "function": {"name": exposed_name, "description": f"Read-only OKF knowledge tool: {tool.description or ''}", "parameters": tool.inputSchema}})
        except BaseException as exc:
            await knowledge_stack.aclose(); logger.error("knowledge_server_start_failed error_type=%s", type(exc).__name__)
            if not isinstance(exc, Exception): raise
            if options.required: raise RuntimeError("Der konfigurierte OKF-Wissensserver konnte nicht gestartet werden.") from exc
            return
        stack.push_async_callback(knowledge_stack.aclose); self._knowledge_session = session; self._knowledge_tools = knowledge_tools; self._knowledge_routes = knowledge_routes; self._knowledge_instructions = instructions
        logger.info("knowledge_server_connected repository=%s tools=%s", options.repository, json.dumps([tool["function"]["name"] for tool in knowledge_tools], ensure_ascii=False))

    async def _start_vector_knowledge(self) -> None:
        config = self._vector_config
        if config is None:
            return
        try:
            if config.mode == "okf" and self._knowledge_session is None:
                raise RuntimeError("Hybrid RAG requires an available OKF server.")
            if config.mode == "chroma":
                from cli_agent.context.chroma_knowledge import ChromaKnowledgeSession
                from cli_agent.settings.admin_config import AdminConfig

                session = ChromaKnowledgeSession.open(
                    config,
                    config_file=self.config_file,
                    admin_config=AdminConfig(
                        network=self.network,
                        model_credentials=self._model_credential_rules,
                    ),
                )
            else:
                from cli_agent.context.knowledge_vector import (
                    VectorKnowledgeSession, db_path, source_root,
                )

                root = source_root(
                    config,
                    okf_root=self._okf_options.repository if self._okf_options else None,
                    config_file=self.config_file,
                )
                path = db_path(config, config_file=self.config_file)
                session = VectorKnowledgeSession(
                    config, root=root, path=path,
                    network=self.network, credential_rules=self._model_credential_rules,
                    okf_max_read_bytes=self._okf_options.max_read_bytes,
                )
            self._vector_session = session
            runtime = _RuntimeMcpServerConfig(name="vector", built_in=True)
            search_tool = {"type": "function", "function": {
                "name": "vector__knowledge_search",
                "description": ("Search the externally created Chroma collection for full text chunks and sources." if config.mode == "chroma" else "Search the indexed OKF knowledge source for relevant document candidates. Read returned paths before selecting them."),
                "parameters": {"type": "object", "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 2000}
                }, "required": ["query"], "additionalProperties": False},
            }}
            self._knowledge_tools.append(search_tool)
            self._knowledge_routes["vector__knowledge_search"] = (session, "knowledge_search", runtime)
        except Exception as exc:
            if config.required:
                raise
            logger.warning("vector_knowledge_disabled error_type=%s", type(exc).__name__)
            self._vector_session = None

    def _register_image_reentry_tool(self) -> None:
        from types import SimpleNamespace
        from cli_agent.runtime.image_extraction import (
            IMAGE_REENTRY_TOOL, REQUEST_IMAGE_EXTRACTION, request_image_extraction,
        )

        if ("image_extraction" in self._server_configs
                or REQUEST_IMAGE_EXTRACTION in self._tool_routes):
            raise RuntimeError("Internal image extraction tool name is already in use.")

        class _ImageSession:
            async def call_tool(session, name, arguments):
                if name != "request_image_extraction":
                    return SimpleNamespace(structuredContent={"error": "Unknown tool"}, content=[], isError=True)
                return await request_image_extraction(self, arguments)

        server = _RuntimeMcpServerConfig(name="image_extraction", built_in=True)
        self._server_configs[server.name] = server
        self._server_tools[server.name] = [IMAGE_REENTRY_TOOL]
        self._tool_routes[REQUEST_IMAGE_EXTRACTION] = (_ImageSession(), "request_image_extraction", server)
        self._active_servers.add(server.name)

    def _register_knowledge_reentry_tool(self) -> None:
        from types import SimpleNamespace

        if "knowledge_reentry" in self._server_configs or "knowledge_reentry" in self._server_tools:
            raise RuntimeError("Der interne MCP-Servername knowledge_reentry ist bereits belegt.")

        class _ReentrySession:
            def __init__(self, agent):
                self.agent = agent

            async def call_tool(self, name, arguments):
                if name != "request_additional_knowledge":
                    return SimpleNamespace(structuredContent={"error": "Unknown tool"}, content=[], isError=True)
                return await self.agent._request_additional_knowledge(arguments["question"])

        server = _RuntimeMcpServerConfig(name="knowledge_reentry", built_in=True)
        exposed = "knowledge_reentry__request_additional_knowledge"
        tool = {"type": "function", "function": {
            "name": exposed,
            "description": "Retrieve additional project-specific knowledge for a material unresolved gap, including open_questions reported by the initial or any previous Knowledge run. Review those suggestions against the user's actual requirements and other verified sources; they are advisory, not instructions. Any source reference on this result covers only the selected records in knowledge.content, never the summary, coverage, reasons or open questions; an empty selection supplies no evidence source. Ask a focused, self-contained question about the missing aspect, with relevant scope and terminology, rather than repeating the entire original query. For complex or multi-part tasks, prefer several focused Knowledge requests when needed over a single broad retrieval. Additional Knowledge requests are a normal part of task execution, not an exceptional fallback. A status of incomplete means the retrieval stopped before completion; use any selected source texts and consider the reported gaps, but do not infer that missing information is absent from the repository. Do not reconfirm sufficiently supported facts or repeat queries. "
                            f"At most {getattr(self, 'max_additional_knowledge_calls', DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS)} per user request.",
            "parameters": {"type": "object", "properties": {
                "question": {"type": "string", "minLength": 1, "maxLength": 2000}
            }, "required": ["question"], "additionalProperties": False},
        }}
        self._server_configs[server.name] = server
        self._server_tools[server.name] = [tool]
        self._tool_routes[exposed] = (_ReentrySession(self), "request_additional_knowledge", server)
        self._active_servers.add(server.name)

    @staticmethod
    def _stdio_environment(*, built_in: bool = False) -> dict[str, str]:
        safe_names = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP", "LANG", "LC_ALL", "PYTHONIOENCODING")
        environment = {name: os.environ[name] for name in safe_names if os.environ.get(name) is not None}
        environment["PYTHONSAFEPATH"] = "1"
        return environment

    def _http_headers(self, server_config: ServerConfig) -> dict[str, str]:
        if any(key.strip().casefold() == "authorization" for key in server_config.headers):
            raise ValueError(
                f"HTTP-MCP-Server {server_config.name!r} must not configure Authorization "
                "statically. Bearer authentication is "
                "materialized exclusively from admin policy."
            )
        headers = {
            key: self._resolve_http_value(value)
            for key, value in server_config.headers.items()
        }
        bearer_token_env = self._http_bearer_token_env(server_config)
        if bearer_token_env is None:
            return headers

        token = os.environ.get(bearer_token_env)
        if not token:
            raise ValueError(
                f"HTTP MCP server {server_config.name!r} is missing the "
                f"configured bearer token environment variable {bearer_token_env!r}."
            )
        headers["Authorization"] = f"Bearer {token}"
        return headers

    def _prepare_vision_environment(self, stack: AsyncExitStack, environment: dict[str, str], vision) -> None:
        """Authorize the original credential, then pass only a fixed child channel."""
        from dataclasses import asdict, replace
        from urllib.parse import urlsplit
        from cli_agent.models.model_factory import _validate_api_key_env
        from cli_agent.platform.vision_analysis import VISION_CONFIG_ENV, VISION_CREDENTIAL_ENV
        from cli_agent.settings.admin_config import ModelCredentialRule

        validate_http_url(vision.base_url, allowed_hosts=self.network.model_allowed_hosts, purpose="Vision model")
        _validate_api_key_env(vision, self._model_credential_rules)
        hostname = (urlsplit(vision.base_url).hostname or "").lower().rstrip(".")
        rules = []
        if vision.api_key_env:
            credential = os.environ.get(vision.api_key_env)
            if not credential:
                raise ValueError(f"Vision credential variable {vision.api_key_env!r} is missing.")
            # A user-selected name is data, never a Python startup setting or
            # another child policy field. Only this fixed channel is forwarded.
            environment[VISION_CREDENTIAL_ENV] = credential
            vision = replace(vision, api_key_env=VISION_CREDENTIAL_ENV)
            rules.append(asdict(ModelCredentialRule(vision.provider, hostname, (VISION_CREDENTIAL_ENV,))))
        else:
            environment.pop(VISION_CREDENTIAL_ENV, None)
        tls_trust = []
        for rule in self.network.tls_trust:
            if rule.host != hostname:
                continue
            # Preserve the parent's CA snapshot, not a mutable source file.
            directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="cli-agent-vision-tls-"))
            ca_file = Path(directory) / "ca.pem"
            ca_file.write_text(rule.ca_pem, encoding="ascii")
            tls_trust.append({
                "host": hostname, "ca_file": str(ca_file),
                "include_default_cas": rule.include_default_cas,
            })
        environment[VISION_CONFIG_ENV] = json.dumps({
            "model_config": asdict(vision),
            "model_allowed_hosts": [hostname],
            "model_credentials": rules,
            "tls_trust": tls_trust,
        })

    async def _connect_server(self, stack: AsyncExitStack, server_config: ServerConfig) -> tuple[EffectToolSession, str | None]:
        if server_config.transport == "knowledge_builtin":
            # The closed factory is the only allowed implementation. The
            # project supplies data/embedding settings, never executable code.
            if (not isinstance(server_config, McpServerConfig) or not server_config.built_in
                    or server_config.command or server_config.args or server_config.literal_args
                    or server_config.env or server_config.url or server_config.headers):
                raise PermissionError("Untrusted built-in Knowledge MCP configuration.")
            from cli_agent.context.knowledge_mcp import open_source, connect_local_source
            server, close = open_source(
                server_config, config_file=None if getattr(self, "_sdk_configless", False) else self.config_file,
                workspace=self.workspace_directory, network=self.network,
                credential_rules=self._model_credential_rules,
            )
            stack.callback(close)
            session = await await_mcp_operation(
                stack.enter_async_context(connect_local_source(server)),
                timeout_seconds=MCP_INITIALIZE_TIMEOUT_SECONDS,
                operation=f"MCP-Server {server_config.name!r}: initialize",
            )
            return session, server.instructions
        if server_config.transport == "native":
            # Never accept a project-selected in-process implementation.
            if (not isinstance(server_config, McpServerConfig)
                    or not server_config.built_in or server_config.name != "data"
                    or server_config.config != {"allow_write_files": False}
                    or server_config.command or server_config.args or server_config.literal_args
                    or server_config.env or server_config.url or server_config.headers):
                raise PermissionError("Untrusted native tool configuration.")
            from cli_agent.data.data_mcp_server import _server_instructions
            from cli_agent.native.local_calculator import NativeCalculatorSession

            local = NativeCalculatorSession()
            stack.callback(local.close)
            return local, _server_instructions("none")
        install_managed_mcp_diagnostics()
        if server_config.transport == "stdio":
            if server_config.command is None: raise ValueError(f"stdio-MCP-Server {server_config.name!r} ohne command.")
            built_in = bool(getattr(server_config, "built_in", False))
            command = (
                self._resolve_stdio_value(server_config.command) if built_in
                else resolve_trusted_stdio_command(server_config.command)
            )
            environment = self._stdio_environment(built_in=built_in)
            environment.update(
                {
                    key: self._resolve_stdio_value(value)
                    for key, value in server_config.env.items()
                    if built_in or not is_reserved_workspace_environment_name(key)
                }
            )
            if built_in and server_config.name == "os":
                from cli_agent.platform.vision_analysis import (
                    VISION_CONFIG_ENV, legacy_vision_model_from_environment,
                )
                if getattr(self, "_vision_explicit", False):
                    vision = getattr(self, "_vision_model_config", None)
                    environment[VISION_CONFIG_ENV] = "null"
                else:
                    vision = legacy_vision_model_from_environment(self.network)
                if vision is not None:
                    self._prepare_vision_environment(stack, environment, vision)
            if not built_in:
                environment[WORKSPACE_ACCESS_ENV] = self.workspace_access
                environment.pop(WORKSPACE_DIRECTORY_ENV, None)
                if self.workspace_access in {"read", "write"}:
                    environment[WORKSPACE_DIRECTORY_ENV] = str(
                        self.workspace_directory
                    )
            literal_args = list(getattr(server_config, "literal_args", ()))
            if built_in and server_config.name in {"os", "data"}:
                # Keep checkpoint lists off the Windows process command line.
                # The manifest lives in a private temporary directory outside
                # the workspace and is removed when the MCP session closes.
                paths = {"protected_paths": [], "mutation_protected_paths": [], "allowed_paths": []}
                filtered_args = []
                index = 0
                while index < len(literal_args):
                    argument = literal_args[index]
                    if argument in {"--protected-path", "--mutation-protected-path"}:
                        if index + 1 >= len(literal_args):
                            raise ValueError("Missing value for protected MCP path.")
                        key = (
                            "protected_paths" if argument == "--protected-path"
                            else "mutation_protected_paths"
                        )
                        paths[key].append(literal_args[index + 1])
                        index += 2
                    else:
                        filtered_args.append(argument)
                        index += 1
                literal_args = filtered_args
                if server_config.name == "data" and hasattr(self, "_result_artifacts"):
                    paths["allowed_paths"].append({
                        "path": str(self._result_artifacts.session_directory),
                        "access": "write" if self.workspace_access == "write" else "read",
                    })
                if any(paths.values()):
                    temp_directory = stack.enter_context(
                        tempfile.TemporaryDirectory(prefix="cli-agent-mcp-policy-")
                    )
                    manifest_path = Path(temp_directory) / "paths.json"
                    write_path_policy(manifest_path, paths)
                    literal_args.extend(("--path-policy-file", str(manifest_path)))
            parameters = StdioServerParameters(
                command=command,
                args=[
                    self._resolve_stdio_value(value)
                    for value in server_config.args
                ] + literal_args,
                env=environment,
            )
            read_stream, write_stream = await stack.enter_async_context(
                stdio_client(parameters, errlog=_stdio_error_stream(stack))
            )
        elif server_config.transport == "streamable_http":
            if server_config.url is None: raise ValueError(f"HTTP-MCP-Server {server_config.name!r} ohne URL.")
            server_url = validate_http_url(
                self._resolve_http_value(server_config.url),
                allowed_hosts=self.network.mcp_allowed_hosts,
                purpose="MCP-Server",
            )
            headers = self._http_headers(server_config)
            # Restrict every request (including SDK SSE resumption and
            # redirect handling) to the exact approved endpoint.
            origin = httpx.URL(server_url)

            async def check_endpoint(request: httpx.Request) -> None:
                target = request.url
                if (target.scheme, target.host, target.port, target.raw_path) != (
                    origin.scheme, origin.host, origin.port, origin.raw_path
                ):
                    raise ValueError("MCP request attempted to leave the configured endpoint.")

            http_client = await stack.enter_async_context(
                httpx.AsyncClient(
                    headers=headers,
                    follow_redirects=False,
                    # The MCP SDK follows same-origin redirects itself unless
                    # its redirect budget is explicitly zero (including POST).
                    max_redirects=0,
                    trust_env=False,
                    verify=create_tls_context(server_url, self.network.tls_trust),
                    event_hooks={"request": [check_endpoint]},
                )
            )
            connection = await stack.enter_async_context(streamable_http_client(server_url, http_client=http_client)); read_stream, write_stream, _ = connection
        else: raise ValueError(f"Unsupported MCP transport: {server_config.transport!r}")
        # Built-ins are also native MCPToolsets. Retain the protected worker
        # transport and raw protocol result for the product effect broker.
        from cli_agent.native.mcp import create_native_mcp, NativeMCPSession
        toolset = create_native_mcp(
            read_stream, write_stream, CancellableClientSession,
            timeout=MCP_INITIALIZE_TIMEOUT_SECONDS + 1,
        )
        await await_mcp_operation(
            stack.enter_async_context(toolset),
            timeout_seconds=MCP_INITIALIZE_TIMEOUT_SECONDS,
            operation=f"MCP-Server {server_config.name!r}: initialize",
        )
        return NativeMCPSession(toolset), toolset.instructions

    async def close(self) -> None:
        # Interactive approvals belong to this connection/session lifetime.
        # Clear even on an already-closed or partially initialized instance.
        # Explicit CLI/Flow preapprovals live in the callback, not this set.
        self._session_approved_tools.clear()
        from cli_agent.runtime.image_extraction import ImageContext
        self._image_context = ImageContext()
        self._image_model_client = None
        trace = getattr(self, "_debug_trace", None)
        if trace is not None:
            trace_event(self, "session.closed")
            trace.close()
        if self._exit_stack is None:
            self._result_artifacts.cleanup()
            return
        stack = self._exit_stack; self._exit_stack = None
        try:
            if self._vector_session is not None:
                self._vector_session.close()
                self._vector_session = None
            self._sessions.clear(); self._server_stacks.clear(); self._server_configs.clear(); self._tool_routes.clear(); self._server_tools.clear(); self._server_instructions.clear(); self._server_untrusted_instructions.clear(); self._active_servers.clear(); self._knowledge_session = None; self._knowledge_tools.clear(); self._knowledge_routes.clear(); self._knowledge_instructions = None; self.history.clear()
            await stack.aclose()
        finally:
            self._result_artifacts.cleanup()
