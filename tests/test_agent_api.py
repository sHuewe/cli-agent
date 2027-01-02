"""Local API regression tests; no external model or MCP service needed."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from cli_agent.interfaces.agent_api import (
    API_HOST, MAX_SESSIONS, AgentApiService, build_parser, create_app,
)


class FakeAgent:
    def __init__(self, session):
        self.session = session
        self.history = []
        self.closed = False
        self.enabled = {"read": True}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.closed = True

    async def ask(self, prompt):
        self.history.append(prompt)
        if prompt == "needs approval":
            gate = getattr(self, "approval_gate", None)
            if gate is not None:
                await gate.wait()
            decision = await self.session.approve("remote__write", {"path": "file.txt"})
            return f"approved={decision}"
        if prompt == "fail":
            raise RuntimeError("secret not for stream")
        if prompt == "slow":
            await asyncio.sleep(10)
        return f"reply {prompt}"

    def tool_states_snapshot(self):
        return [{"name": "read", "enabled": self.enabled["read"]}]

    def context_states_snapshot(self):
        return [{"id": "file-a", "enabled": True}]

    def okf_status_snapshot(self):
        return {"configured": False, "enabled": False}

    def set_tool_enabled(self, name, *, enabled):
        self.enabled[name] = enabled

    def set_context_enabled(self, name, *, enabled):
        assert name == "file-a"

    def set_okf_enabled(self, *, enabled):
        raise AssertionError("OKF disabled")


def make_test_service():
    agents = []
    def factory(session):
        agent = FakeAgent(session)
        agents.append(agent)
        return agent
    return AgentApiService(factory), agents


def headers(service):
    return {"Authorization": f"Bearer {service.token}"}


async def client_for(service):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(service)),
        base_url="http://127.0.0.1:8765",
    )


@pytest.mark.asyncio
async def test_auth_origin_and_host_guards():
    service, _agents = make_test_service()
    async with await client_for(service) as client:
        assert (await client.get("/health")).status_code == 401
        assert (await client.get("/health", headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert (await client.get("/health", headers={**headers(service), "Origin": "http://malicious"})).status_code == 403
        assert (await client.get("/health", headers={**headers(service), "Host": "evil.com"})).status_code == 403
        assert (await client.get("/health", headers={**headers(service), "X-Forwarded-Host": "evil.com"})).status_code == 403
        assert (await client.get("/health", headers=headers(service))).json() == {"status": "ok"}
    await service.shutdown()


def test_cli_no_host_override():
    assert API_HOST == "127.0.0.1"
    parser = build_parser()
    assert parser.parse_args(["--with-os-read"]).os_access == "read"
    assert parser.parse_args([]).approve_tool == []
    assert parser.parse_args([
        "--approve-tool", "os__write_file",
        "--approve-tool", "external__search",
    ]).approve_tool == ["os__write_file", "external__search"]
    with pytest.raises(SystemExit):
        parser.parse_args(["--host", "0.0.0.0"])


@pytest.mark.asyncio
async def test_context_is_bounded_to_existing_tools():
    service, agents = make_test_service()
    async with await client_for(service) as client:
        sid = (await client.post("/sessions", headers=headers(service))).json()["session_id"]
        url = f"/sessions/{sid}/context"
        assert (await client.patch(url, json={"tools": {"os__write_file": True}}, headers=headers(service))).status_code == 400
        assert (await client.patch(url, json={"okf": True}, headers=headers(service))).status_code == 400
        assert (await client.patch(url, json={"tools": {"read": "true"}}, headers=headers(service))).status_code == 400
        assert (await client.patch(url, json={"tools": {"read": False}}, headers=headers(service))).status_code == 200
        assert agents[0].enabled["read"] is False
        assert (await client.get(url, headers=headers(service))).json()["tools"][0]["enabled"] is False
    await service.shutdown()


@pytest.mark.asyncio
async def test_session_limit_and_shutdown():
    service, agents = make_test_service()
    sessions = [await service.create() for _ in range(MAX_SESSIONS)]
    with pytest.raises(OverflowError):
        await service.create()
    await service.shutdown()
    assert all(agent.closed for agent in agents)
    assert not service.sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("telemetry_granted", [False, True])
@pytest.mark.parametrize("audit_enabled", [False, True])
@pytest.mark.parametrize("evidence_validation_enabled", [False, True])
async def test_factory_configuration_uses_server_owned_capabilities(
    tmp_path, monkeypatch, telemetry_granted, audit_enabled, evidence_validation_enabled, capsys,
):
    from cli_agent.settings import admin_config
    from cli_agent.interfaces import agent_api
    from cli_agent.settings import config
    from cli_agent.platform import execution
    from cli_agent.context import file_context
    from cli_agent.platform import logging_setup
    from cli_agent.models import model_factory
    from cli_agent.interfaces.agent_api import build_service
    from dataclasses import dataclass

    @dataclass
    class FakeModel:
        model: str = "default"

    @dataclass
    class FakeConfig:
        model: FakeModel
        logging: object
        telemetry: object = config.TelemetryConfig()
        agent: object = config.AgentConfig()
        mcp_servers: tuple = ()
        okf: object = None
        knowledge_vector: object = None

    fake_config = FakeConfig(model=FakeModel(), logging=SimpleNamespace(),
                             telemetry=config.TelemetryConfig(enabled=True),
                             agent=config.AgentConfig(evidence_validation_enabled=evidence_validation_enabled))
    fake_admin = SimpleNamespace(
        network=object(), model_credentials=(), web=SimpleNamespace(providers=()),
        mcp=object(), telemetry_enabled=telemetry_granted,
    )
    from cli_agent.security import audit as audit_module
    from cli_agent.security.audit_remote import RemoteAuditConfig

    remote = RemoteAuditConfig(enabled=True, endpoint="https://collector.example/v1/logs")
    fake_admin.security_audit_enabled = audit_enabled
    fake_admin.security_audit_revision = "api-test"
    fake_admin.security_audit_remote = remote
    remote_records = []
    remote_configs = []
    monkeypatch.setattr(
        audit_module, "remote_audit_sink",
        lambda cfg: remote_configs.append(cfg) or SimpleNamespace(emit=remote_records.append),
    )
    captured = []
    approval_fallbacks = []
    from cli_agent.platform import telemetry
    telemetry_started = []
    monkeypatch.setattr(telemetry, "configure_telemetry", telemetry_started.append)

    async def approve_from_session(self, tool_name, arguments):
        approval_fallbacks.append((self, tool_name, arguments))
        return "session"

    monkeypatch.setattr(agent_api.AgentSession, "approve", approve_from_session)
    monkeypatch.setattr(config, "load_config", lambda _: fake_config)
    monkeypatch.setattr(admin_config, "load_admin_config", lambda: fake_admin)
    monkeypatch.setattr(logging_setup, "configure_logging", lambda _: None)
    monkeypatch.setattr(model_factory, "create_model_client", lambda *a, **kw: "model-client")
    monkeypatch.setattr(execution, "resolve_excluded_paths", lambda *a: ())
    monkeypatch.setattr(execution, "apply_workspace_access_override", lambda cfg, **kw: cfg)
    monkeypatch.setattr(execution, "apply_data_override", lambda cfg, **kw: cfg)
    monkeypatch.setattr(execution, "apply_named_mcp_overrides", lambda cfg, **kw: cfg)

    class FakeConstructedAgent:
        def __init__(self, *args, **kwargs):
            captured.append((args, kwargs))
            self.session = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(file_context, "ContextFileCliAgent", FakeConstructedAgent)

    args = build_parser().parse_args([
        "--workspace", str(tmp_path), "--model", "override", "--with-os-read",
        "--approve-tool", "os__write_file", "--approve-tool", "external__search",
    ])
    service = build_service(args)
    session = await service.create()
    assert captured[0][0][0] == tmp_path.resolve()
    assert captured[0][0][1] == "model-client"
    assert captured[0][1]["workspace_access"] == "read"
    assert captured[0][1]["evidence_validation_enabled"] is evidence_validation_enabled
    assert "dump_llm_context" not in captured[0][1]
    assert session.agent.telemetry_config.enabled is telemetry_granted
    assert telemetry_started == [session.agent.telemetry_config]
    assert fake_config.telemetry.enabled is True
    callback = captured[0][1]["approval_callback"]
    assert await callback("os__write_file", {"path": "a.txt"}) is True
    assert await callback("external__search", {"query": "q"}) is True
    assert await callback("os__write_file_extra", {"path": "b.txt"}) == "session"
    assert await callback("OS__write_file", {}) == "session"
    assert await callback("os__*", {}) == "session"
    assert approval_fallbacks == [
        (session, "os__write_file_extra", {"path": "b.txt"}),
        (session, "OS__write_file", {}),
        (session, "os__*", {}),
    ]
    assert fake_config.model.model == "default"
    if audit_enabled:
        assert remote_configs == [remote]
        assert isinstance(session.agent._security_audit, audit_module.SecurityAudit)
        audit_module.record_security_event(session.agent, "tool_dispatch", "started")
        records = [json.loads(line) for line in remote_records]
        assert [record["event"] for record in records] == ["policy_active", "tool_dispatch"]
        assert all(record["policy_revision"] == "api-test" for record in records)
        assert capsys.readouterr().err == "".join(remote_records)
    else:
        assert not hasattr(session.agent, "_security_audit")
        assert remote_configs == remote_records == []
    await service.shutdown()


def test_api_start_rejects_invalid_static_start_options(tmp_path):
    from cli_agent.interfaces.agent_api import build_service
    invalid_port = build_parser().parse_args(["--port", "0"])
    with pytest.raises(ValueError, match="Port"):
        build_service(invalid_port)
    absent = build_parser().parse_args(["--workspace", str(tmp_path / "missing")])
    with pytest.raises(ValueError, match="Workspace"):
        build_service(absent)
    excluded = build_parser().parse_args([
        "--workspace", str(tmp_path), "--exclude-path", "secret"
    ])
    with pytest.raises(ValueError, match="--exclude-path requires OS access\\."):
        build_service(excluded)


@pytest.mark.asyncio
async def test_concurrent_creation_reserves_capacity_before_startup():
    from cli_agent.interfaces.agent_api import AgentSession
    ready = asyncio.Event()
    original_start = AgentSession.start

    async def slow_start(self):
        await ready.wait()
        return await original_start(self)

    service, agents = make_test_service()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(AgentSession, "start", slow_start)
        pending = [asyncio.create_task(service.create()) for _ in range(MAX_SESSIONS)]
        await asyncio.sleep(0)
        assert len(service.sessions) == MAX_SESSIONS
        with pytest.raises(OverflowError):
            await service.create()
        ready.set()
        sessions = await asyncio.gather(*pending)
    assert len(sessions) == MAX_SESSIONS
    await service.shutdown()
    assert all(a.closed for a in agents)


@pytest.mark.asyncio
async def test_start_failure_frees_reserved_session_slot():
    from cli_agent.interfaces.agent_api import AgentSession
    original_start = AgentSession.start

    async def failed_start(self):
        raise RuntimeError("startup fails")

    service, _ = make_test_service()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(AgentSession, "start", failed_start)
        with pytest.raises(RuntimeError, match="startup fails"):
            await service.create()
    assert not service.sessions
    session = await service.create()
    assert session.id in service.sessions
    await service.shutdown()


def test_cli_startup_flushes_token_before_uvicorn(monkeypatch, capsys):
    """A supervisor reading piped stdout must see the credential immediately."""
    import sys
    from cli_agent.interfaces import agent_api

    service, _agents = make_test_service()
    monkeypatch.setattr(agent_api, "build_service", lambda args: service)
    monkeypatch.setattr(sys, "argv", ["cli-agent-api", "--port", "9876"])
    observed = []

    class Stream:
        def __init__(self):
            self.pending = ""
            self.flushed = []

        def write(self, text):
            self.pending += text

        def flush(self):
            self.flushed.append(self.pending)
            self.pending = ""

    stream = Stream()
    monkeypatch.setattr(sys, "stdout", stream)

    def fake_run(app, **kwargs):
        observed.append((list(stream.flushed), kwargs))
        assert stream.pending == ""
        assert f"Bearer-Token: {service.token}" in "".join(stream.flushed)
        assert "cli-agent-api: http://127.0.0.1:9876" in "".join(stream.flushed)

    import uvicorn
    monkeypatch.setattr(uvicorn, "run", fake_run)
    agent_api.main()
    assert observed[0][1]["host"] == "127.0.0.1"
    assert observed[0][1]["proxy_headers"] is False


@pytest.mark.asyncio
async def test_replay_capacity_adapts_to_knowledge_and_custom_limits():
    from cli_agent.interfaces.agent_api import MAX_EVENTS_PER_RUN, REPLAY_EVENTS_PER_TOOL
    service, _ = make_test_service()
    session = await service.create()
    agent = session.agent
    assert session._replay_capacity() >= MAX_EVENTS_PER_RUN
    agent.max_tool_calls = 2500
    agent._knowledge_config = SimpleNamespace(max_tool_calls=1000)
    agent.max_additional_knowledge_calls = 2
    capacity = session._replay_capacity()
    assert capacity >= (2500 + 3 * 1000) * REPLAY_EVENTS_PER_TOOL
    run = session.submit("custom")
    assert run.max_events == capacity
    await service.shutdown()


@pytest.mark.asyncio
async def test_browser_run_without_sse_times_out_and_releases_session(monkeypatch):
    from cli_agent.interfaces import agent_api
    monkeypatch.setattr("cli_agent.interfaces.agent_api_sessions.BROWSER_SSE_CONNECT_TIMEOUT", 0.04)
    service, agents = make_test_service()
    session = await service.create()
    try:
        waiting = session.submit("needs approval", require_listener=True)
        for _ in range(200):
            if waiting.done:
                break
            await asyncio.sleep(0.005)
        assert waiting.status == "failed"
        assert "SSE client" in (waiting.error or "")
        assert not agents[0].history
        assert not session._busy
        # Headless clients continue to be able to run without an SSE listener.
        next_run = session.submit("hello")
        for _ in range(100):
            if next_run.done:
                break
            await asyncio.sleep(0.005)
        assert next_run.answer == "reply hello"
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_old_sse_run_subscriber_cannot_unlock_new_browser_run():
    service, agents = make_test_service()
    session = await service.create()
    try:
        previous = session.submit("first")
        for _ in range(100):
            if previous.done:
                break
            await asyncio.sleep(0.005)
        assert previous.done
        session.subscribe(previous)
        current = session.submit("needs approval", require_listener=True)
        try:
            for _ in range(100):
                if current.status == "running":
                    break
                await asyncio.sleep(0.005)
            assert current.status == "running"
            assert not session.broker._pending
            assert agents[0].history == ["first"]
            session.subscribe(current)
            for _ in range(100):
                if session.broker._pending:
                    break
                await asyncio.sleep(0.005)
            assert session.broker._pending
            session.unsubscribe(previous)
            assert session.broker._pending
            session.broker.deny_all()
            for _ in range(100):
                if current.done:
                    break
                await asyncio.sleep(0.005)
            assert current.answer == "approved=False"
        finally:
            if current.listeners:
                session.unsubscribe(current)
            if previous.listeners:
                session.unsubscribe(previous)
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_agui_http_validation_bounded_json_and_proprietary_routes_removed():
    from cli_agent.interfaces.agent_api import MAX_JSON_BYTES
    service, _agents = make_test_service()
    async with await client_for(service) as client:
        endpoint = "/ag-ui"
        auth = {**headers(service), "Accept": "text/event-stream"}
        data = {"threadId": "thread", "runId": "run",
                "protocolVersion": "1.0",
                "messages": [{"id": "u", "role": "user", "content": "hello"}]}
        for invalid in (
            {"messages": []},
            {"threadId": "x"},
            {"threadId": "x", "runId": "y", "messages": "wrong"},
        ):
            assert (await client.post(endpoint, json=invalid, headers=auth)).status_code == 400
        for bad in (b"[]", b"not-json", b"garbage" * (MAX_JSON_BYTES // 7 + 1)):
            response = await client.post(endpoint, content=bad, headers={
                **auth, "Content-Type": "application/json"
            })
            assert response.status_code == 400
        assert (await client.post(endpoint, content=b"{}", headers={
            **auth, "Content-Type": "text/plain"
        })).status_code == 400
        assert (await client.post(endpoint, json=data, headers={**headers(service), "Accept": "text/plain"})).status_code == 406
        assert (await client.post(endpoint, json=data, headers=auth)).status_code == 200
        assert (await client.post(endpoint, json=data, headers=auth)).status_code == 409
        sid = next(iter(service.sessions))
        for method, url in (
            ("post", f"/sessions/{sid}/runs"),
            ("get", f"/sessions/{sid}/runs/foo"),
            ("get", f"/sessions/{sid}/runs/foo/events"),
            ("post", f"/sessions/{sid}/runs/foo/approvals/bar"),
        ):
            assert (await getattr(client, method)(url, headers=auth)).status_code == 404
    await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("internal_tool", [
    "agent__create_plan",
    "agent__update_plan",
    "agent__complete_plan_step",
    "agent__add_evidence",
    "agent__update_evidence",
    "agent__publish_artifact",
])
async def test_agui_rejects_frontend_tools_shadowing_internal_tools(internal_tool):
    """Client tools must never intercept server-owned evidence or artifact calls."""
    service, agents = make_test_service()
    try:
        async with await client_for(service) as client:
            response = await client.post(
                "/ag-ui",
                json={
                    "threadId": "internal-tool-collision",
                    "runId": "collision-run",
                    "protocolVersion": "1.0",
                    "messages": [{"id": "u", "role": "user", "content": "hello"}],
                    "tools": [{
                        "name": internal_tool,
                        "description": "Frontend shadow of a server-owned tool",
                        "parameters": {"type": "object", "properties": {}},
                    }],
                },
                headers={**headers(service), "Accept": "text/event-stream"},
            )
            assert response.status_code == 400
            assert "MCP-colliding tool name" in response.text
            # Product-reserved tool names are rejected during preflight,
            # before starting a session or MCP worker.
            assert agents == []
            assert not service.sessions
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_agui_limits_session_mutations_while_running():
    service, agents = make_test_service()
    # Standalone thread IDs are explicitly mapped to isolated MCP sessions.
    session = await service.resolve_agui_thread("held-external-thread")
    gate = asyncio.Event()
    async def held_ask(prompt):
        await gate.wait()
        return "done"
    agents[0].ask = held_ask
    try:
        async with await client_for(service) as client:
            params = {"threadId": "held-external-thread", "runId": "held",
                      "protocolVersion": "1.0",
                      "messages": [{"id": "u", "role": "user", "content": "hello"}]}
            active = asyncio.create_task(client.post("/ag-ui", json=params, headers={
                **headers(service), "Accept": "text/event-stream"
            }))
            for _ in range(200):
                if session._busy:
                    break
                await asyncio.sleep(.005)
            assert session._busy
            response = await client.patch(
                f"/sessions/{session.id}/context",
                json={"tools": {"read": False}}, headers=headers(service)
            )
            assert response.status_code == 409
            assert agents[0].enabled["read"]
            assert (await client.post("/ag-ui", json={
                **params, "runId": "busy-again",
            }, headers={**headers(service), "Accept": "text/event-stream"})).status_code == 409
            gate.set()
            assert (await active).status_code == 200
    finally:
        gate.set()
        await service.shutdown()


@pytest.mark.asyncio
async def test_configured_standalone_session_keeps_tool_policy_in_agui_run():
    """The configured agent, not a fresh default one, handles the AG-UI call."""
    service, agents = make_test_service()
    try:
        async with await client_for(service) as client:
            auth = headers(service)
            created = await client.post("/sessions", headers=auth)
            assert created.status_code == 201
            sid = created.json()["session_id"]
            patched = await client.patch(
                f"/sessions/{sid}/context",
                json={"tools": {"read": False}}, headers=auth,
            )
            assert patched.status_code == 200
            assert agents[0].enabled["read"] is False
            response = await client.post(
                "/ag-ui",
                json={"threadId": sid, "runId": "bound-run",
                      "messages": [{"id": "u", "role": "user", "content": "hello"}]},
                headers={**auth, "Accept": "text/event-stream"},
            )
            assert response.status_code == 200
            assert response.headers["x-cli-agent-session-id"] == sid
            assert "RUN_FINISHED" in response.text
            assert len(agents) == 1
            assert agents[0].enabled["read"] is False
            assert agents[0].history[-1] == "hello"
            assert len(service.sessions) == 1
            assert (await client.get(
                f"/sessions/{sid}/context", headers=auth
            )).json()["tools"][0]["enabled"] is False
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_published_artifact_download_is_session_bound_and_authenticated():
    service, _ = make_test_service()
    async with await client_for(service) as client:
        sid = (await client.post("/sessions", headers=headers(service))).json()["session_id"]
        session = service.sessions[sid]
        session.agent._result_artifacts = SimpleNamespace(
            read_registered=lambda path: b"export-data" if path == "registered.csv" else b"wrong"
        )
        artifact_id = "a" * 32
        session.published_artifacts[artifact_id] = {
            "path": "registered.csv", "filename": "report.csv", "mime_type": "text/csv",
        }
        from cli_agent.interfaces.agent_api import _artifact_thread_token
        url = f"/threads/{_artifact_thread_token(sid)}/artifacts/{artifact_id}"
        assert (await client.get(url)).status_code == 401
        assert (await client.get(url, headers=headers(service))).content == b"export-data"
        assert (await client.get(url, headers=headers(service))).headers["cache-control"] == "no-store"
        assert (await client.get(url, headers=headers(service))).headers["content-disposition"].startswith("attachment;")
        assert (await client.get(
            f"/threads/{sid}/artifacts/{'b' * 32}", headers=headers(service)
        )).status_code == 404
        session.published_artifacts.clear()
        assert (await client.get(url, headers=headers(service))).status_code == 404
    await service.shutdown()


@pytest.mark.asyncio
async def test_browser_download_requires_valid_tab_lease():
    service, _ = make_test_service()
    session = await service.create()
    session.agent._result_artifacts = SimpleNamespace(
        read_registered=lambda path: b"document"
    )
    artifact_id = "c" * 32
    session.published_artifacts[artifact_id] = {
        "path": "registered.md", "filename": "report.md", "mime_type": "text/markdown",
    }
    ui = {
        "token": "browser-secret",
        "origin": "http://127.0.0.1:8765",
        "registry": SimpleNamespace(is_owner=lambda sid, lease: (
            sid == session.id and lease == "valid-lease"
        )),
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
        base_url="http://127.0.0.1:8765",
    ) as client:
        from cli_agent.interfaces.agent_api import _artifact_thread_token
        endpoint = f"/threads/{_artifact_thread_token(session.id)}/artifacts/{artifact_id}"
        browser_headers = {
            "Authorization": "Bearer browser-secret",
            "X-Cli-Agent-Browser": "1",
            "X-Cli-Agent-Lease": "valid-lease",
        }
        assert (await client.get(endpoint, headers=browser_headers)).content == b"document"
        assert (await client.get(endpoint, headers={
            **browser_headers, "X-Cli-Agent-Lease": "invalid",
        })).status_code in {401, 403}
        assert (await client.delete(endpoint, headers=browser_headers)).status_code in {401, 403}
    await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_id", [
    "report#1", "report/1", "report?1", ".", "..",
    "report/artifacts/other", "äö雪", "report%2F1",
])
async def test_artifact_download_thread_ids_with_url_delimiters(thread_id):
    from cli_agent.interfaces.agent_api import AgentRun, _artifact_thread_token

    service, _ = make_test_service()
    session = await service.resolve_agui_thread(thread_id)
    session.agent._result_artifacts = SimpleNamespace(
        read_registered=lambda path: b"report" if path == "report.csv" else b"unexpected"
    )
    session._run = AgentRun(id="run", thread_id=thread_id, prompt="export",
                            agui=True, status="running")
    artifact_id = "d" * 32
    await session.on_agent_event("artifact_published", {
        "call_id": "call", "id": artifact_id, "path": "report.csv",
        "filename": "report.csv", "mime_type": "text/csv",
    })
    await session.on_agent_event("tool_finished", {
        "call_id": "call", "status": "success",
    })
    result = session._run.events[-1][1]
    url = result["content"][1]["source"]["value"]
    assert url == f"/threads/{_artifact_thread_token(thread_id)}/artifacts/{artifact_id}"
    assert all(char not in url for char in "#?%")
    try:
        async with await client_for(service) as client:
            assert (await client.get(url)).status_code == 401
            response = await client.get(url, headers=headers(service))
            assert response.status_code == 200
            assert response.content == b"report"
            assert (await client.get(
                f"/threads/{_artifact_thread_token(thread_id)}/artifacts/{'e' * 32}",
                headers=headers(service),
            )).status_code == 404
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_browser_artifact_download_uses_decoded_thread_id_for_lease():
    from cli_agent.interfaces.agent_api import _artifact_thread_token

    service, _ = make_test_service()
    session = await service.create()
    artifact_id = "f" * 32
    session.agent._result_artifacts = SimpleNamespace(
        read_registered=lambda path: b"browser-document"
    )
    session.published_artifacts[artifact_id] = {
        "path": "report.md", "filename": "report.md", "mime_type": "text/markdown",
    }
    ui = {
        "token": "browser-secret",
        "origin": "http://127.0.0.1:8765",
        "registry": SimpleNamespace(is_owner=lambda sid, lease: (
            sid == session.id and lease == "valid-lease"
        )),
    }
    endpoint = f"/threads/{_artifact_thread_token(session.id)}/artifacts/{artifact_id}"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
            base_url="http://127.0.0.1:8765",
        ) as client:
            browser_headers = {
                "Authorization": "Bearer browser-secret",
                "X-Cli-Agent-Browser": "1",
                "X-Cli-Agent-Lease": "valid-lease",
            }
            response = await client.get(endpoint, headers=browser_headers)
            assert response.status_code == 200
            assert response.content == b"browser-document"
            assert (await client.get(endpoint, headers={
                **browser_headers, "X-Cli-Agent-Lease": "invalid",
            })).status_code == 403
            assert (await client.get(
                f"/threads/{_artifact_thread_token('other')}/artifacts/{artifact_id}",
                headers=browser_headers,
            )).status_code == 403
            assert (await client.get(
                f"/threads/{session.id}/artifacts/{artifact_id}",
                headers=browser_headers,
            )).status_code == 403
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_real_published_artifact_is_revoked_on_in_place_change(tmp_path):
    from dataclasses import asdict
    from cli_agent.interfaces.agent_api import _artifact_thread_token
    from cli_agent.platform.artifact_publication import register_artifact
    from cli_agent.security.mcp_result_artifacts import McpResultArtifacts

    service, _ = make_test_service()
    store = McpResultArtifacts(tmp_path, ())
    try:
        async with await client_for(service) as client:
            sid = (await client.post("/sessions", headers=headers(service))).json()["session_id"]
            session = service.sessions[sid]
            session.agent._result_artifacts = store
            relative = store.save_export("original", "csv")
            artifact_id, descriptor = register_artifact(store, relative, "export.csv")
            session.published_artifacts[artifact_id] = asdict(descriptor)
            url = f"/threads/{_artifact_thread_token(sid)}/artifacts/{artifact_id}"
            assert (await client.get(url, headers=headers(service))).content == b"original"
            path = tmp_path / relative
            path.write_bytes(b"modified")
            response = await client.get(url, headers=headers(service))
            assert response.status_code == 404
            assert b"modified" not in response.content
    finally:
        store.cleanup()
        await service.shutdown()
    assert path.read_bytes() == b"modified"
