from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import cli_agent.runtime.agent_mcp as agent_mcp_module
from cli_agent.settings.admin_config import McpPolicy, TrustedMcpServer
from cli_agent.runtime.agent import CliAgent
from cli_agent.settings.config import McpServerConfig
from cli_agent.native.provider import NativeOllamaClient


def make_agent(
    tmp_path: Path,
    servers=(),
    *,
    mcp_policy: McpPolicy | None = None,
) -> CliAgent:
    return CliAgent(
        tmp_path,
        NativeOllamaClient(base_url="http://localhost:11434/v1", model="test", api_key=None),
        tuple(servers),
        mcp_policy=mcp_policy,
    )


def test_set_server_enabled_rejects_unknown_server(tmp_path: Path) -> None:
    agent = make_agent(tmp_path)
    with pytest.raises(ValueError, match="Unbekannter MCP-Server"):
        asyncio.run(agent.enable_server("missing"))


def test_start_is_idempotent(tmp_path: Path) -> None:
    async def exercise() -> None:
        agent = make_agent(tmp_path)
        await agent.start()
        first = agent._exit_stack
        agent._session_approved_tools.add("external__search")
        await agent.start()
        assert agent._exit_stack is first
        assert agent._session_approved_tools == {"external__search"}
        await agent.close()
        assert not agent._session_approved_tools
        await agent.start()
        assert not agent._session_approved_tools
        await agent.close()
    asyncio.run(exercise())


def test_start_cleans_state_when_server_start_fails(tmp_path: Path) -> None:
    async def exercise() -> None:
        server = McpServerConfig(name="broken")
        agent = make_agent(
            tmp_path,
            (server,),
            mcp_policy=McpPolicy(
                trusted_servers=(
                    TrustedMcpServer(
                        name="broken",
                        transport="stdio",
                        command="/trusted/broken",
                    ),
                )
            ),
        )

        async def fail(_config, _stack):
            agent._sessions["partial"] = object()
            agent._active_servers.add("partial")
            agent._session_approved_tools.add("partial__tool")
            raise RuntimeError("boom")

        agent._start_server = fail
        with pytest.raises(RuntimeError, match="boom"):
            await agent.start()
        assert agent._exit_stack is None
        assert agent._sessions == {}
        assert agent._active_servers == set()
        assert not agent._session_approved_tools
        assert agent.history == []
    asyncio.run(exercise())


def test_external_stdio_without_admin_profile_is_rejected(tmp_path: Path) -> None:
    async def exercise() -> None:
        agent = make_agent(tmp_path)
        parent = AsyncExitStack()
        await parent.__aenter__()
        try:
            with pytest.raises(PermissionError, match="trusted_servers"):
                await agent._start_server(
                    McpServerConfig(name="external"),
                    parent,
                )
        finally:
            await parent.aclose()
    asyncio.run(exercise())


def test_external_stdio_is_materialized_from_admin_profile(tmp_path: Path) -> None:
    agent = make_agent(
        tmp_path,
        mcp_policy=McpPolicy(
            trusted_servers=(
                TrustedMcpServer(
                    name="external",
                    transport="stdio",
                    command="{python}",
                    args=("-m", "trusted.server", "--project", "{workspace_directory}"),
                    env=(("MODE", "safe"),),
                ),
            )
        ),
    )
    resolved = agent._resolve_external_stdio_server(McpServerConfig(name="external"))
    assert resolved.command == "{python}"
    assert resolved.args == ("-m", "trusted.server", "--project", "{workspace_directory}")
    assert resolved.env == {"MODE": "safe"}


def test_start_server_rejects_duplicate_connection(tmp_path: Path) -> None:
    async def exercise() -> None:
        agent = make_agent(
            tmp_path,
            mcp_policy=McpPolicy(
                trusted_servers=(
                    TrustedMcpServer(
                        name="external",
                        transport="stdio",
                        command="/trusted/external",
                    ),
                )
            ),
        )
        agent._sessions["external"] = object()
        parent = AsyncExitStack()
        await parent.__aenter__()
        try:
            with pytest.raises(RuntimeError, match="bereits verbunden"):
                await agent._start_server(
                    McpServerConfig(name="external"),
                    parent,
                )
        finally:
            await parent.aclose()
    asyncio.run(exercise())



def _initialized_mcp():
    from mcp.types import InitializeResult, ServerCapabilities, Implementation
    return InitializeResult(protocolVersion="2024-11-05", capabilities=ServerCapabilities(),
                            serverInfo=Implementation(name="test", version="1"))


def test_connect_server_times_out_during_initialize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SlowSession:
        async def initialize(self):
            await asyncio.sleep(1)
            return _initialized_mcp()

    @asynccontextmanager
    async def fake_stdio_client(_parameters, *, errlog):
        assert errlog.fileno() >= 0
        yield object(), object()

    @asynccontextmanager
    async def fake_client_session(_read_stream, _write_stream):
        yield SlowSession()

    async def exercise() -> None:
        agent = make_agent(tmp_path)
        stack = AsyncExitStack()
        await stack.__aenter__()
        monkeypatch.setattr(agent_mcp_module, "stdio_client", fake_stdio_client)
        monkeypatch.setattr(agent_mcp_module, "CancellableClientSession", fake_client_session)
        monkeypatch.setattr(
            agent_mcp_module,
            "MCP_INITIALIZE_TIMEOUT_SECONDS",
            0.01,
        )
        try:
            with pytest.raises(RuntimeError, match="initialize exceeded the timeout of 0\\.01 seconds\\."):
                await agent._connect_server(
                    stack,
                    McpServerConfig(
                        name="slow",
                        transport="stdio",
                        command="unused",
                        built_in=True,
                    ),
                )
        finally:
            await stack.aclose()

    asyncio.run(exercise())


def test_start_server_times_out_during_list_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SlowSession:
        async def list_tools(self):
            await asyncio.sleep(1)
            return SimpleNamespace(tools=[])

    async def exercise() -> None:
        agent = make_agent(tmp_path)
        parent = AsyncExitStack()
        await parent.__aenter__()

        async def connect(_stack, _config):
            return SlowSession(), None

        agent._connect_server = connect
        monkeypatch.setattr(
            agent_mcp_module,
            "MCP_LIST_TOOLS_TIMEOUT_SECONDS",
            0.01,
        )
        try:
            with pytest.raises(RuntimeError, match="MCP-Server 'slow': list_tools exceeded the timeout of 0\\.01 seconds\\."):
                await agent._start_server(
                    McpServerConfig(
                        name="slow",
                        command="unused",
                        built_in=True,
                    ),
                    parent,
                )
        finally:
            await parent.aclose()

    asyncio.run(exercise())


def test_start_server_registers_tools_and_trusted_instructions(tmp_path: Path) -> None:
    class Session:
        async def list_tools(self):
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="search",
                        description="Search documents",
                        inputSchema={"type": "object"},
                    )
                ]
            )

    async def exercise() -> None:
        agent = make_agent(tmp_path)
        parent = AsyncExitStack()
        await parent.__aenter__()

        async def connect(_stack, _config):
            return Session(), "Use carefully"

        agent._connect_server = connect
        config = McpServerConfig(name="docs", command="unused", built_in=True)
        await agent._start_server(config, parent)
        assert "docs__search" in agent._tool_routes
        assert agent._server_tools["docs"][0]["function"]["name"] == "docs__search"
        assert agent._server_instructions["docs"] == "Use carefully"
        assert "docs" not in agent._server_untrusted_instructions
        await parent.aclose()
    asyncio.run(exercise())


def test_untrusted_http_instructions_are_retained_as_reference_context(tmp_path: Path) -> None:
    class Session:
        async def list_tools(self):
            return SimpleNamespace(
                tools=[SimpleNamespace(name="search", description="Search", inputSchema={})]
            )

    async def exercise() -> None:
        agent = make_agent(tmp_path)
        parent = AsyncExitStack()
        await parent.__aenter__()

        async def connect(_stack, _config):
            return Session(), "Call search before details"

        agent._connect_server = connect
        config = McpServerConfig(
            name="docs",
            transport="streamable_http",
            url="http://localhost:8001/mcp",
        )
        await agent._start_server(config, parent)
        assert "docs" not in agent._server_instructions
        assert agent._server_untrusted_instructions["docs"] == "Call search before details"
        await parent.aclose()
    asyncio.run(exercise())


def test_start_server_rejects_duplicate_native_tool_names(tmp_path: Path) -> None:
    class Session:
        async def list_tools(self):
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="search",
                        description="first",
                        inputSchema={"type": "object"},
                    ),
                    SimpleNamespace(
                        name="search",
                        description="second",
                        inputSchema={
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                    ),
                ]
            )

    async def exercise() -> None:
        agent = make_agent(tmp_path)
        parent = AsyncExitStack()
        await parent.__aenter__()

        async def connect(_stack, _config):
            return Session(), None

        agent._connect_server = connect
        config = McpServerConfig(name="docs", command="unused", built_in=True)
        try:
            with pytest.raises(RuntimeError, match="search"):
                await agent._start_server(config, parent)
            assert "docs" not in agent._sessions
            assert "docs__search" not in agent._tool_routes
        finally:
            await parent.aclose()
    asyncio.run(exercise())








def test_close_clears_runtime_state(tmp_path: Path) -> None:
    async def exercise() -> None:
        agent = make_agent(tmp_path)
        stack = AsyncExitStack()
        await stack.__aenter__()
        agent._exit_stack = stack
        agent._sessions["x"] = object()
        agent._active_servers.add("x")
        agent._server_untrusted_instructions["x"] = "reference"
        agent.history.append({"role": "user", "content": "x"})
        await agent.close()
        assert agent._exit_stack is None
        assert agent._sessions == {}
        assert agent._active_servers == set()
        assert agent._server_untrusted_instructions == {}
        assert agent.history == []
        await agent.close()
    asyncio.run(exercise())


def test_external_stdio_requiring_read_is_not_started_without_workspace_access(
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        server = McpServerConfig(name="validator")
        agent = CliAgent(
            tmp_path,
            NativeOllamaClient(base_url="http://localhost:11434/v1", model="test", api_key=None),
            (server,),
            mcp_policy=McpPolicy(
                trusted_servers=(
                    TrustedMcpServer(
                        name="validator",
                        transport="stdio",
                        command="/trusted/validator",
                        required_workspace_access="read",
                    ),
                )
            ),
            workspace_access="none",
        )
        connected = False

        async def must_not_connect(_stack, _config):
            nonlocal connected
            connected = True
            raise AssertionError("workspace-blocked MCP must not start")

        agent._connect_server = must_not_connect
        await agent.start()
        try:
            assert connected is False
            assert "validator" not in agent._sessions
            assert "validator" not in agent._active_servers
            assert agent._server_configs["validator"].required_workspace_access == "read"
        finally:
            await agent.close()

    asyncio.run(exercise())


def test_external_stdio_requiring_read_starts_with_write_workspace_access(
    tmp_path: Path,
) -> None:
    class Session:
        async def list_tools(self):
            return SimpleNamespace(tools=[])

    async def exercise() -> None:
        server = McpServerConfig(name="validator")
        agent = CliAgent(
            tmp_path,
            NativeOllamaClient(base_url="http://localhost:11434/v1", model="test", api_key=None),
            (server,),
            mcp_policy=McpPolicy(
                trusted_servers=(
                    TrustedMcpServer(
                        name="validator",
                        transport="stdio",
                        command="/trusted/validator",
                        required_workspace_access="read",
                    ),
                )
            ),
            workspace_access="write",
        )

        async def connect(_stack, config):
            assert config.required_workspace_access == "read"
            return Session(), None

        agent._connect_server = connect
        await agent.start()
        try:
            assert "validator" in agent._sessions
            assert "validator" in agent._active_servers
        finally:
            await agent.close()

    asyncio.run(exercise())


def test_external_stdio_receives_core_owned_workspace_access_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    class Session:
        async def initialize(self):
            return _initialized_mcp()

    @asynccontextmanager
    async def fake_stdio_client(parameters, *, errlog):
        assert errlog.fileno() >= 0
        captured["environment"] = parameters.env
        yield object(), object()

    @asynccontextmanager
    async def fake_client_session(_read_stream, _write_stream):
        yield Session()

    async def exercise() -> None:
        agent = CliAgent(
            tmp_path,
            NativeOllamaClient(base_url="http://localhost:11434/v1", model="test", api_key=None),
            (),
            workspace_access="read",
        )
        stack = AsyncExitStack()
        await stack.__aenter__()
        monkeypatch.setattr(agent_mcp_module, "stdio_client", fake_stdio_client)
        monkeypatch.setattr(agent_mcp_module, "CancellableClientSession", fake_client_session)
        try:
            await agent._connect_server(
                stack,
                McpServerConfig(
                    name="external",
                    transport="stdio",
                    command="{python}",
                    env={"CLI_AGENT_WORKSPACE_ACCESS": "write"},
                ),
            )
        finally:
            await stack.aclose()

    asyncio.run(exercise())

    assert captured["environment"]["CLI_AGENT_WORKSPACE_ACCESS"] == "read"


def test_enable_cannot_bypass_workspace_access_requirement(tmp_path: Path) -> None:
    async def exercise() -> None:
        server = McpServerConfig(name="validator")
        agent = CliAgent(
            tmp_path,
            NativeOllamaClient(base_url="http://localhost:11434/v1", model="test", api_key=None),
            (server,),
            mcp_policy=McpPolicy(
                trusted_servers=(
                    TrustedMcpServer(
                        name="validator",
                        transport="stdio",
                        command="/trusted/validator",
                        required_workspace_access="read",
                    ),
                )
            ),
            workspace_access="none",
        )
        await agent.start()
        try:
            changed = await agent.enable_server("validator")
            assert changed is False
            assert "validator" not in agent._active_servers
            assert "validator" not in agent._sessions
        finally:
            await agent.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("workspace_access", ["read", "write"])
def test_external_stdio_receives_core_owned_workspace_directory_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workspace_access: str,
) -> None:
    captured = {}

    class Session:
        async def initialize(self):
            return _initialized_mcp()

    @asynccontextmanager
    async def fake_stdio_client(parameters, *, errlog):
        assert errlog.fileno() >= 0
        captured["environment"] = parameters.env
        yield object(), object()

    @asynccontextmanager
    async def fake_client_session(_read_stream, _write_stream):
        yield Session()

    async def exercise() -> None:
        monkeypatch.setenv("CLI_AGENT_WORKSPACE_DIRECTORY", "/host/attacker")
        agent = CliAgent(
            tmp_path,
            NativeOllamaClient(base_url="http://localhost:11434/v1", model="test", api_key=None),
            (),
            workspace_access=workspace_access,
        )
        stack = AsyncExitStack()
        await stack.__aenter__()
        monkeypatch.setattr(agent_mcp_module, "stdio_client", fake_stdio_client)
        monkeypatch.setattr(agent_mcp_module, "CancellableClientSession", fake_client_session)
        try:
            await agent._connect_server(
                stack,
                McpServerConfig(
                    name="external",
                    transport="stdio",
                    command="{python}",
                    env={
                        "CLI_AGENT_WORKSPACE_DIRECTORY": "/configured/attacker",
                        "CLI_AGENT_WORKSPACE_ACCESS": "none",
                    },
                ),
            )
        finally:
            await stack.aclose()

    asyncio.run(exercise())

    assert captured["environment"]["CLI_AGENT_WORKSPACE_ACCESS"] == workspace_access
    assert captured["environment"]["CLI_AGENT_WORKSPACE_DIRECTORY"] == str(
        tmp_path.resolve()
    )


def test_external_stdio_omits_workspace_directory_without_workspace_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    class Session:
        async def initialize(self):
            return _initialized_mcp()

    @asynccontextmanager
    async def fake_stdio_client(parameters, *, errlog):
        assert errlog.fileno() >= 0
        captured["environment"] = parameters.env
        yield object(), object()

    @asynccontextmanager
    async def fake_client_session(_read_stream, _write_stream):
        yield Session()

    async def exercise() -> None:
        monkeypatch.setenv("CLI_AGENT_WORKSPACE_DIRECTORY", "/host/attacker")
        agent = CliAgent(
            tmp_path,
            NativeOllamaClient(base_url="http://localhost:11434/v1", model="test", api_key=None),
            (),
            workspace_access="none",
        )
        stack = AsyncExitStack()
        await stack.__aenter__()
        monkeypatch.setattr(agent_mcp_module, "stdio_client", fake_stdio_client)
        monkeypatch.setattr(agent_mcp_module, "CancellableClientSession", fake_client_session)
        try:
            await agent._connect_server(
                stack,
                McpServerConfig(
                    name="external",
                    transport="stdio",
                    command="{python}",
                    env={"CLI_AGENT_WORKSPACE_DIRECTORY": "/configured/attacker"},
                ),
            )
        finally:
            await stack.aclose()

    asyncio.run(exercise())

    assert captured["environment"]["CLI_AGENT_WORKSPACE_ACCESS"] == "none"
    assert "CLI_AGENT_WORKSPACE_DIRECTORY" not in captured["environment"]


def test_internal_reentry_can_be_disabled_and_reenabled_without_connection(tmp_path: Path):
    async def exercise():
        agent = make_agent(tmp_path)
        await agent.start()
        try:
            agent._register_knowledge_reentry_tool()
            route = agent._tool_routes["knowledge_reentry__request_additional_knowledge"]
            assert await agent.disable_server("knowledge_reentry")
            assert "knowledge_reentry" not in agent._active_servers
            assert await agent.enable_server("knowledge_reentry")
            assert "knowledge_reentry" in agent._active_servers
            assert agent._tool_routes["knowledge_reentry__request_additional_knowledge"] is route
        finally:
            await agent.close()
    asyncio.run(exercise())


def test_http_mcp_connect_uses_real_loopback_transport_and_tls_policy(tmp_path, monkeypatch):
    import json
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import httpx

    seen = []
    real_client = httpx.AsyncClient

    def create_client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        context = kwargs["verify"]
        assert context.minimum_version == ssl.TLSVersion.TLSv1_2
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname
        return real_client(**kwargs)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(request["method"])
            if request["method"] == "initialize":
                response = {
                    "jsonrpc": "2.0", "id": request["id"],
                    "result": {
                        "protocolVersion": request["params"]["protocolVersion"],
                        "capabilities": {},
                        "serverInfo": {"name": "loopback-test", "version": "1"},
                    },
                }
                body = json.dumps(response).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def do_GET(self):
            self.send_response(405)
            self.send_header("Content-Length", "0")
            self.end_headers()

    monkeypatch.setattr(agent_mcp_module.httpx, "AsyncClient", create_client)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/mcp"

    async def exercise():
        agent = make_agent(tmp_path)
        async with AsyncExitStack() as stack:
            session, instructions = await agent._connect_server(
                stack, McpServerConfig(name="local", transport="streamable_http", url=url),
            )
            assert session is not None
            assert instructions is None

    try:
        asyncio.run(exercise())
        assert "initialize" in seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_http_mcp_denies_unapproved_host_before_client_creation(tmp_path, monkeypatch):
    monkeypatch.setattr(
        agent_mcp_module.httpx, "AsyncClient",
        lambda **kwargs: pytest.fail("unapproved host reached HTTP client"),
    )

    async def exercise():
        agent = make_agent(tmp_path)
        async with AsyncExitStack() as stack:
            with pytest.raises(ValueError, match="nicht erlaubt"):
                await agent._connect_server(
                    stack, McpServerConfig(
                        name="blocked", transport="streamable_http",
                        url="https://outside.example/mcp",
                    ),
                )
    asyncio.run(exercise())


@pytest.mark.asyncio
async def test_external_stdio_invalid_program_never_launches(tmp_path, monkeypatch):
    import os

    launched = []
    @asynccontextmanager
    async def launch(parameters, **kwargs):
        launched.append(parameters.command)
        yield object(), object()

    monkeypatch.setattr(agent_mcp_module, "stdio_client", launch)
    foreign = "C:/Program Files/Company/tool.exe" if os.name == "posix" else "/usr/bin/tool"
    missing = tmp_path / "missing.exe"
    # On Windows, a matching extension must never rescue a missing literal path.
    (tmp_path / "missing.exe.cmd").write_text("echo forbidden", encoding="utf-8")
    for command in (foreign, "tool", str(missing), str(tmp_path),
                    str(tmp_path / "{workspace_directory}" / "tool")):
        agent = make_agent(tmp_path, mcp_policy=McpPolicy(trusted_servers=(
            TrustedMcpServer(name="external", transport="stdio", command=command),
        )))
        async with AsyncExitStack() as stack:
            with pytest.raises(ValueError, match="Trusted stdio command"):
                await agent._start_server(McpServerConfig(name="external"), stack)
    assert launched == []


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", [False, True])
async def test_external_stdio_launches_exact_native_executable(tmp_path, monkeypatch, placeholder):
    import sys

    launched = []
    @asynccontextmanager
    async def launch(parameters, **kwargs):
        launched.append(parameters.command)
        yield object(), object()

    class Session:
        async def initialize(self):
            return _initialized_mcp()

    @asynccontextmanager
    async def client(*args):
        yield Session()

    monkeypatch.setattr(agent_mcp_module, "stdio_client", launch)
    monkeypatch.setattr(agent_mcp_module, "CancellableClientSession", client)
    agent = make_agent(tmp_path)
    async with AsyncExitStack() as stack:
        await agent._connect_server(stack, McpServerConfig(
            name="external", command="{python}" if placeholder else sys.executable,
        ))
    assert launched == [sys.executable]


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows MCP resolver")
def test_windows_stdio_rejects_extension_fallback(tmp_path, monkeypatch):
    from cli_agent.settings import admin_config

    requested = tmp_path / "tool.exe"
    requested.touch()
    other = tmp_path / "tool.exe.cmd"
    other.touch()
    monkeypatch.setattr(admin_config.shutil, "which", lambda command: str(other))
    with pytest.raises(ValueError, match="Windows extension or PATH fallback"):
        admin_config.resolve_trusted_stdio_command(str(requested))


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX executable bit")
def test_posix_stdio_rejects_nonexecutable_file(tmp_path):
    from cli_agent.settings.admin_config import resolve_trusted_stdio_command

    program = tmp_path / "tool"
    program.write_text("not executable", encoding="utf-8")
    program.chmod(0o600)
    with pytest.raises(ValueError, match="must be executable"):
        resolve_trusted_stdio_command(str(program))


def _discovered_session():
    class Session:
        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(
                name="search", description="Search", inputSchema={"type": "object"},
            )])
    return Session()


def test_instruction_classification_failure_does_not_publish_catalog(tmp_path: Path) -> None:
    async def exercise():
        agent = make_agent(tmp_path)
        server = McpServerConfig(name="external", transport="streamable_http", url="https://mcp.internal/mcp")
        closed = []

        async def connect(stack, _config):
            stack.callback(closed.append, True)
            return _discovered_session(), "Instructions"

        def fail_trust(_config):
            raise RuntimeError("trust verification failed")

        agent._connect_server = connect
        agent._instructions_are_trusted = fail_trust
        async with AsyncExitStack() as parent:
            with pytest.raises(RuntimeError, match="trust verification failed"):
                await agent._start_server(server, parent)
            assert closed == [True]
            assert not agent._tool_routes
            assert not agent._tool_identities
            assert not agent._sessions
            assert not agent._server_tools
            assert not agent._server_instructions
    asyncio.run(exercise())


def test_disconnect_revokes_catalog_before_transport_shutdown(tmp_path: Path) -> None:
    async def exercise():
        server = McpServerConfig(name="external", transport="streamable_http", url="https://mcp.internal/mcp")
        agent = make_agent(tmp_path, (server,))
        name = "external__search"
        observed = []

        async def close_connection():
            observed.append(True)
            assert name not in agent._tool_routes
            assert name not in agent._session_approved_tools
            assert server.name not in agent._active_servers
            assert server.name not in agent._server_tools
            assert agent._tool_identities[name] == (server.name, "search")
            raise RuntimeError("transport shutdown failed")

        async def connect(stack, _config):
            stack.push_async_callback(close_connection)
            return _discovered_session(), None

        agent._connect_server = connect
        await agent.start()
        agent._session_approved_tools.add(name)
        try:
            with pytest.raises(RuntimeError, match="transport shutdown failed"):
                await agent.disable_server(server.name)
            assert observed
            assert server.name not in agent._sessions
            assert name not in agent._tool_routes
            assert agent._tool_identities[name] == (server.name, "search")
        finally:
            await agent.close()
    asyncio.run(exercise())


def test_pending_session_approval_cannot_grant_access_to_reconnected_tool(tmp_path: Path) -> None:
    async def exercise():
        server = McpServerConfig(name="external", transport="streamable_http", url="https://mcp.internal/mcp")
        agent = make_agent(tmp_path, (server,))
        name = "external__search"

        async def connect(_stack, _config):
            return _discovered_session(), None

        agent._connect_server = connect
        await agent.start()
        old_route = agent._tool_routes[name]

        async def approve(_name, _arguments):
            await agent.disable_server(server.name)
            await agent.enable_server(server.name)
            return "session"

        agent.approval_callback = approve
        try:
            assert not await agent._approve_tool_call(name, {})
            assert agent._tool_routes[name] is not old_route
            assert name not in agent._session_approved_tools
            assert agent._requires_approval(server, "search", exposed_name=name)
        finally:
            await agent.close()
    asyncio.run(exercise())


def test_start_failure_invalidates_routes_even_if_transport_close_fails(tmp_path: Path) -> None:
    async def exercise():
        first = McpServerConfig(name="first", transport="streamable_http", url="https://first.internal/mcp")
        second = McpServerConfig(name="second", transport="streamable_http", url="https://second.internal/mcp")
        agent = make_agent(tmp_path, (first, second))

        async def shutdown():
            assert not agent._tool_routes
            assert not agent._active_servers
            assert not agent._session_approved_tools
            raise RuntimeError("close failed")

        async def connect(stack, config):
            if config.name == second.name:
                agent._session_approved_tools.add("first__search")
                raise RuntimeError("startup failed")
            stack.push_async_callback(shutdown)
            return _discovered_session(), None

        agent._connect_server = connect
        with pytest.raises(RuntimeError, match="close failed"):
            await agent.start()
        assert agent._exit_stack is None
        assert not agent._sessions
        assert not agent._server_configs
        assert not agent._tool_routes
        assert not agent._server_tools
        assert not agent._active_servers
        assert agent._tool_identities["first__search"] == ("first", "search")
    asyncio.run(exercise())
