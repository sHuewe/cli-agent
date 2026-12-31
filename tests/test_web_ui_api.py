"""Regression coverage for the embedded Web UI transported through AgentApiService."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from cli_agent.interfaces.agent_api import AgentApiService, create_app
from cli_agent.interfaces.web_ui_sessions import BrowserSessionRegistry


def _browser_translation_shim() -> str:
    """Provide the actual German JSON catalog to isolated browser JS tests."""
    import json
    from cli_agent.interfaces.web_ui_locales import get_locale

    entries = get_locale("de")
    assert entries is not None
    assert "tools.group" in entries and "error.messageTooLarge" in entries
    return (
        "const t = (key, values = {}) => { const messages = " +
        json.dumps(entries, ensure_ascii=False) +
        "; return Object.entries(values).reduce((text, [name, value]) => " +
        'text.split("{" + name + "}").join(String(value)), messages[key] || key); };' +
        chr(10)
    )


class BrowserAgent:
    def __init__(self, session):
        self.session = session
        self.requests = []
        self.reset_count = 0
        self.enabled_tools = {"os__read_file": True}
        self.context_enabled = {"file:0": True, "web:0": True}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass

    async def ask(self, prompt):
        self.requests.append(prompt)
        return "Antwort: " + prompt

    def working_messages_snapshot(self):
        return [{"role": "user", "content": "hello"}]

    def knowledge_run_snapshots(self):
        return [{"id": "knowledge-1", "backend": "okf", "origin": "initial",
                 "status": "failed", "model_request_status": "failed",
                 "messages": [{"role": "user", "content": "knowledge input"}],
                 "tools": []}]

    def cleanup_run_snapshots(self):
        return [{"id": "cleanup-1", "trigger": "plan_changed",
                 "messages": [{"role": "assistant", "content": "{}"}],
                 "processing_result": {"status": "unchanged"}}]

    def evidence_validation_run_snapshots(self):
        return [{"id": "validation-1", "evidence_id": "finding", "attempt": 1,
                 "messages": [{"role": "assistant", "content": "{}"}],
                 "processing_result": {"status": "supported"}}]

    def working_tools_snapshot(self):
        return [{"type": "function", "function": {"name": "agent__activate_skill",
                "description": "Activate a skill", "parameters": {"type": "object"}}}]

    def current_tools_snapshot(self):
        return self.working_tools_snapshot() + [
            {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
            for name, enabled in self.enabled_tools.items() if enabled
        ]

    def working_tool_discovery_snapshot(self):
        return {"direct": ["agent__activate_skill"], "activated": [],
                "deferred": [{"name": "os__read_file", "description": "Read"}]}

    def current_tool_discovery_snapshot(self, definitions):
        return {"direct": [t["function"]["name"] for t in definitions],
                "activated": [], "deferred": []}

    def tool_states_snapshot(self):
        return [{"name": k, "enabled": v} for k, v in self.enabled_tools.items()]

    def context_states_snapshot(self):
        return [{"id": k, "enabled": v, "kind": k.split(":")[0]}
                for k, v in self.context_enabled.items()]

    def okf_status_snapshot(self):
        return {"configured": False, "enabled": False}

    def set_tool_enabled(self, name, *, enabled):
        self.enabled_tools[name] = enabled

    def set_context_enabled(self, name, *, enabled):
        self.context_enabled[name] = enabled

    def reset_history(self):
        self.reset_count += 1

    def token_usage_text(self):
        return "42 tokens"


def browser_headers():
    return {"Authorization": "Bearer browser-secret", "X-Cli-Agent-Browser": "1"}


@pytest.mark.asyncio
async def test_embedded_ui_auth_routes_and_state_lifecycle():
    agents = []

    def factory(session):
        agent = BrowserAgent(session)
        agents.append(agent)
        return agent

    service = AgentApiService(factory)
    session = await service.create()
    stopped = []
    ui = {
        "token": "browser-secret", "session_id": session.id,
        "registry": BrowserSessionRegistry(service, session.id),
        "origin": "http://127.0.0.1:9191",
        "info": {"model": "test", "workspace": "/workspace", "mcp_servers": []},
        "shutdown": lambda: stopped.append(True),
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
        base_url="http://127.0.0.1:9191",
    ) as client:
        assert (await client.get("/")).status_code == 200
        assert (await client.get("/assets/app.js")).status_code == 200
        i18n = await client.get("/assets/i18n.js")
        assert i18n.status_code == 200
        assert i18n.headers["content-type"].startswith("application/javascript")
        assert "script-src 'self'" in i18n.headers["content-security-policy"]
        assert i18n.headers["cache-control"] == "no-store"
        assert "cli-agent-ui-language" in i18n.text
        manifest = await client.get("/assets/i18n/locales.json")
        assert manifest.status_code == 200
        from cli_agent.interfaces.web_ui_locales import available_locales
        assert manifest.json() == available_locales()
        assert {"en", "de"}.issubset(manifest.json())
        assert manifest.headers["cache-control"] == "no-store"
        for code in ("en", "de"):
            catalog = await client.get(f"/assets/i18n/{code}.json")
            assert catalog.status_code == 200
            assert catalog.json()["session.new"]
            assert catalog.headers["content-security-policy"]
            assert catalog.headers["cache-control"] == "no-store"
        assert (await client.get("/assets/i18n/NOT-A-LANGUAGE.json")).status_code == 404
        assert (await client.get("/assets/i18n/locales.json", headers={"Host": "evil.example"})).status_code == 403
        assert (await client.get("/assets/i18n/en.json", headers={"Origin": "https://example.com"})).status_code == 403
        assert (await client.get("/assets/i18n.js", headers={"Host": "evil.example"})).status_code == 403
        assert "WebSocket(wsUrl)" not in (await client.get("/assets/app.js")).text
        assert (await client.post("/ui/bootstrap", json={})).status_code == 401
        headers = browser_headers()
        auth = {**headers, "Origin": ui["origin"]}
        claimed = (await client.post("/ui/bootstrap", json={}, headers=auth)).json()
        assert claimed["session_id"] == session.id
        assert claimed["lease"]
        headers = {**headers, "X-Cli-Agent-Lease": claimed["lease"]}
        auth = {**headers, "Origin": ui["origin"]}
        assert (await client.post("/ui/bootstrap", json={}, headers=auth)).status_code == 409
        assert (await client.post("/ui/bootstrap", json={}, headers={**auth, "Host": "evil.example"})).status_code == 403
        assert (await client.post("/ui/bootstrap", json={}, headers={**auth, "X-Forwarded-Host": "evil.example"})).status_code == 403
        assert (await client.get("/health", headers=headers)).status_code == 401
        assert (await client.post("/sessions", json={}, headers={**headers, "Origin": ui["origin"]})).status_code == 403
        assert (await client.get("/sessions/not-ours/working-context", headers=headers)).status_code == 403
        assert (await client.get(f"/sessions/{session.id}/working-context", headers=browser_headers())).status_code == 403

        uri = f"/sessions/{session.id}"
        working = (await client.get(uri + "/working-context", headers=headers)).json()
        assert working["messages"][0]["content"] == "hello"
        assert working["working_tools"] == agents[0].working_tools_snapshot()
        assert working["current_tools"] == agents[0].current_tools_snapshot()
        assert working["working_tool_discovery"] == agents[0].working_tool_discovery_snapshot()
        assert working["current_tool_discovery"] == agents[0].current_tool_discovery_snapshot(working["current_tools"])
        assert {tool["name"] for tool in working["tools"]} == {"os__read_file"}
        assert working["knowledge_runs"][0]["status"] == "failed"
        assert working["knowledge_runs"][0]["messages"][0]["content"] == "knowledge input"
        assert working["cleanup_runs"][0]["id"] == "cleanup-1"
        assert working["cleanup_runs"][0]["processing_result"]["status"] == "unchanged"
        assert working["evidence_validation_runs"][0]["processing_result"]["status"] == "supported"
        assert working["evidence_validation_runs"][0]["evidence_id"] == "finding"
        assert {c["id"] for c in working["contexts"]} == {"file:0", "web:0"}
        assert (await client.get(uri + "/usage", headers=headers)).json()["text"] == "42 tokens"
        assert (await client.patch(uri + "/context",
            json={"contexts": {"file:0": False, "web:0": False},
                  "tools": {"os__read_file": False}},
            headers={**headers, "Origin": ui["origin"]})).status_code == 200
        assert agents[0].context_enabled == {"file:0": False, "web:0": False}
        assert agents[0].enabled_tools["os__read_file"] is False
        updated = (await client.get(uri + "/working-context", headers=headers)).json()
        assert updated["working_tools"] == working["working_tools"]
        assert updated["current_tools"] == working["working_tools"]
        assert updated["tools"] == [{"name": "os__read_file", "enabled": False}]
        # A visible but non-toggleable built-in must not acquire a new control
        # endpoint merely because it appears in the diagnostic response.
        assert (await client.patch(uri + "/context",
            json={"tools": {"agent__activate_skill": False}},
            headers={**headers, "Origin": ui["origin"]})).status_code == 400
        assert (await client.post(uri + "/reset", json={},
            headers={**headers, "Origin": "http://evil.example"})).status_code == 403
        assert (await client.post(uri + "/reset", json={},
            headers={**headers, "Origin": ui["origin"]})).status_code == 200
        assert agents[0].reset_count == 1

        for command in ("exit", "QUIT", " Quit "):
            response = await client.post(
                "/ag-ui", json={
                    "threadId": session.id, "runId": "exit-" + command,
                    "protocolVersion": "1.0",
                    "messages": [{"id": "u", "role": "user", "content": command}],
                }, headers={**auth, "Accept": "text/event-stream"},
            )
            assert response.status_code == 400
        assert agents[0].requests == []
        assert stopped == []

        # Proprietary run/approval routes were intentionally removed.
        assert (await client.post(uri + "/runs", json={"prompt": "hi"},
                                  headers=auth)).status_code == 404
        assert (await client.get(uri + "/runs/test/events",
                                 headers=headers)).status_code == 404
        assert (await client.post(uri + "/runs/test/approvals/a",
                                  json={"decision": "yes"},
                                  headers=auth)).status_code == 404

        for invalid in (
            {"command": "add_web_context", "argument": "example.com"},
            {"command": "enable", "argument": "server with spaces"},
            {"command": "tokens", "argument": "extra"},
            {"command": "unknown", "argument": "x"},
            {"command": "add_web_context"},
        ):
            bad = await client.post(
                "/ui/command", json={"session_id": session.id, **invalid},
                headers=auth,
            )
            assert bad.status_code == 400
        assert agents[0].requests == []

        valid = await client.post("/ui/command", json={
            "session_id": session.id, "command": "tokens",
        }, headers=auth)
        assert valid.status_code == 200
        assert valid.json()["answer"] == "Antwort: tokens"

        result = await client.post("/ag-ui", json={
            "threadId": session.id, "runId": "browser-run",
            "protocolVersion": "1.0",
            "messages": [{"id": "u", "role": "user", "content": "hi"}],
        }, headers={**auth, "Accept": "text/event-stream"})
        assert result.status_code == 200
        assert "RUN_FINISHED" in result.text
        assert "Antwort: hi" in result.text
        assert agents[0].requests == ["tokens", "hi"]

        assert (await client.post("/ui/render", json={"text": "**safe**"},
            headers={**headers, "Origin": ui["origin"]})).status_code == 200
        # A browser must not be able to shut down the entire Python process.
        assert (await client.post("/ui/shutdown", json={},
            headers={**headers, "Origin": ui["origin"]})).status_code == 404
        assert stopped == []
        assert session.id in service.sessions
    await service.shutdown()


@pytest.mark.asyncio
async def test_cli_initial_context_and_output_are_run_on_session_worker():
    class Target:
        def __init__(self):
            self.writes = []

        def write_text(self, text):
            self.writes.append(text)

    created = []
    def factory(session):
        agent = BrowserAgent(session)
        created.append(agent)
        return agent

    target = Target()
    service = AgentApiService(
        factory, output_target=target,
        initial_commands=("add_web_context https://example.org",),
    )
    session = await service.create()
    assert session.initial_messages == ["Antwort: add_web_context https://example.org"]
    run = session.submit("ordinary")
    for _ in range(100):
        if run.done:
            break
        await asyncio.sleep(.005)
    assert run.answer == "Antwort: ordinary"
    assert target.writes == ["Antwort: ordinary"]
    assert created[0].requests == ["add_web_context https://example.org", "ordinary"]
    await service.shutdown()


def test_bootstrap_preserves_initial_context_diagnostics():
    """The web UI must not clear initial context-loading errors on bootstrap."""
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    bootstrap = API_APP_JS.split("async function bootstrap() {", 1)[1]
    # Initial messages are displayed by the session-event handler; the
    # transcript should be cleared *before* emitting that event.
    assert bootstrap.index("chat.replaceChildren();") < bootstrap.index(
        'emit({type: "session", ...response});'
    )
    assert 'for (const message of payload.initial_messages || [])' in API_APP_JS
    assert "function dismissApproval()" in API_APP_JS
    assert "event.type === \"RUN_FINISHED\"" in API_APP_JS


def test_browser_rendering_failures_fall_back_to_plain_text():
    """A failed optional Markdown request must never hide the model answer."""
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    assert 'async function renderAnswer(text)' in API_APP_JS
    assert 'catch (_error) {' in API_APP_JS.split(
        "async function renderAnswer(text)", 1
    )[1].split("async function watchRun", 1)[0]
    assert 'emit({type: "answer", content: answer, html: await renderAnswer(answer)});' in API_APP_JS
    assert 'addMessage("assistant", content, await renderAnswer(content));' in API_APP_JS
    assert 'element.textContent = content;' in API_APP_JS


def test_local_exit_and_quit_are_not_sent_to_agent():
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    dispatch = API_APP_JS.split('if (msg.type === "message") {', 1)[1]
    assert '["exit", "quit"].includes(msg.content.trim().toLowerCase())' in dispatch
    assert dispatch.index('await deleteUnusedSession(sessionId);') < dispatch.index(
        'api("/ag-ui", "POST", input)'
    )
    assert 'api("/ui/shutdown"' not in API_APP_JS
    # Label text comes from the Jinja template and data-i18n, not a
    # startup assignment that would overwrite custom project labels.
    assert 'quit.textContent = t("session.end");' not in API_APP_JS
    assert 'const quit = document.getElementById("quit");' in API_APP_JS
    assert 'quit.disabled = busy || disconnected;' in API_APP_JS
    assert 'void deleteUnusedSession(sessionId).catch(showApiError);' in API_APP_JS


def test_browser_buttons_submit_structured_commands():
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    dispatch = API_APP_JS.split("async function dispatchAction(msg)", 1)[1]
    assert 'msg.type === "command"' in dispatch
    assert 'api("/ui/command", "POST", {' in dispatch
    assert 'api("/ag-ui", "POST", input)' in dispatch
    # Do not assemble unchecked commands into ordinary prompt strings.
    assert 'promptText = msg.command +' not in dispatch


def test_browser_agui_transcript_compaction_with_real_javascript(tmp_path):
    """Drive the embedded JS compactor, not a Python reimplementation."""
    import shutil
    import subprocess

    from cli_agent.interfaces.web_ui_api import API_APP_JS

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed for embedded browser JS assertions.")
    start = API_APP_JS.index("  const MAX_SYNCED_MESSAGES")
    stop = API_APP_JS.index("  async function dispatchAction(msg)", start)
    logic = API_APP_JS[start:stop]
    script = logic + """
    const makeInput = messages => ({
      threadId: "thread", runId: "run", protocolVersion: "1.0", messages
    });
    const messages = [];
    for (let n = 0; n < 300; n++) {
      messages.push({id: "u" + n, role: "user", content: "question"});
      messages.push({id: "a" + n, role: "assistant", content: "answer"});
    }
    const bounded = compactAguiHistory(makeInput(messages));
    if (bounded.length > 480 || bounded.length <= 0)
      throw new Error("Message bound ineffective");
    if (bounded[0].role !== "user" ||
        bounded[bounded.length - 1].id !== "a299")
      throw new Error("Turn boundaries or latest response lost");

    const big = [];
    for (let n = 0; n < 24; n++) {
      big.push({id: "u" + n, role: "user", content: "Ü".repeat(25000)});
      big.push({id: "a" + n, role: "assistant", content: "🎯".repeat(8000)});
    }
    const byteBounded = compactAguiHistory(makeInput(big));
    const bytes = new TextEncoder().encode(JSON.stringify(makeInput(byteBounded))).length;
    if (bytes > 800000) throw new Error("UTF-8 payload limit ineffective");
    if (byteBounded.at(-1).id !== "a23")
      throw new Error("Latest response lost to byte limit");
    if (byteBounded[0].role !== "user")
      throw new Error("Oversized trim breaks conversation turns");

    const last = makeInput([{id: "latest", role: "user", content: "x".repeat(810000)}]);
    let rejected = false;
    try { compactAguiHistory(last); }
    catch (err) { rejected = String(err.message).includes("zu groß"); }
    if (!rejected) throw new Error("Overlarge latest turn must be rejected");

    const resume = makeInput([
      {id: "old", role: "user", content: "x".repeat(550000)},
      {id: "old-answer", role: "assistant", content: "ok"},
      {id: "current", role: "user", content: "approve this"},
      {id: "pending", role: "assistant", content: "",
       toolCalls: [{id:"tool1", type:"function",
                    function:{name:"show", arguments:"{}"}}]},
      {id: "result", role: "tool", toolCallId: "tool1", content: "done"},
    ]);
    const compactedResume = compactAguiHistory(resume);
    if (compactedResume.at(-1).id !== "result")
      throw new Error("Latest tool result was removed");
    console.log("ok");
    """
    # Execute a UTF-8 file rather than passing a long command line or using
    # stdin. Use files for output too: Windows subprocess.communicate() can
    # time out waiting for pipe reader threads even after Node has exited.
    source = tmp_path / "transcript-compaction.cjs"
    stdout_path = tmp_path / "node-stdout.txt"
    stderr_path = tmp_path / "node-stderr.txt"
    source.write_text(_browser_translation_shim() + script, encoding="utf-8")
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        result = subprocess.run(
            [node, str(source)], stdin=subprocess.DEVNULL,
            stdout=stdout, stderr=stderr, timeout=120, check=False,
        )
    assert result.returncode == 0, stderr_path.read_text(encoding="utf-8", errors="replace")
    assert stdout_path.read_text(encoding="utf-8").strip() == "ok"


def test_browser_agui_messages_are_trimmed_before_post_and_restored_after_rejection():
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    assert "result.messages = compactAguiHistory(result);" in API_APP_JS
    dispatch = API_APP_JS.split('if (msg.type === "message") {', 1)[1]
    assert "input = aguiInput();" in dispatch
    assert "aguiMessages = input.messages;" in dispatch
    assert "aguiMessages.pop();" in dispatch
    assert 'const MAX_SYNCED_MESSAGES = 480;' in API_APP_JS
    assert 'const MAX_SYNCED_REQUEST_BYTES = 800000;' in API_APP_JS


def test_browser_wire_transcript_is_bounded_without_truncating_latest_prompt():
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    bound = API_APP_JS.split("function boundAguiMessages() {", 1)[1].split(
        "function aguiInput(", 1
    )[0]
    assert "MAX_WIRE_MESSAGES = 240" in API_APP_JS
    assert "MAX_WIRE_BYTES = 400 * 1024" in API_APP_JS
    assert "new TextEncoder()" in bound
    assert "aguiMessages.length - MAX_WIRE_MESSAGES" in bound
    assert "aguiMessages = aguiMessages.slice(start)" in bound
    assert "if (start >= aguiMessages.length)" in bound
    assert "aguiMessages[0].role !== \"user\"" in bound
    assert "messages: boundAguiMessages()" in API_APP_JS
    assert "chat.replaceChildren();" in API_APP_JS
    # The browser display is not truncated when the AG-UI wire history is.
    assert "chat.replaceChildren()" not in bound


def test_cancelled_exit_confirmation_keeps_composer_interactive():
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    form = API_APP_JS.split('form.addEventListener("submit",', 1)[1].split(
        'prompt.addEventListener("keydown"', 1
    )[0]
    assert '["exit", "quit"].includes(content.toLowerCase())' in form
    assert form.index('void deleteUnusedSession(sessionId)') < form.index(
        'addMessage("user", content, null, images)'
    )
    assert form.index('void deleteUnusedSession(sessionId)') < form.index(
        'setBusy(true)'
    )
    dispatch = API_APP_JS.split('async function dispatchAction(msg)', 1)[1]
    assert 'if (sessionId) setBusy(false);' in dispatch


def test_paused_approval_sessions_are_actionable_in_sessions_dialog():
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    rendered = API_APP_JS.split('async function refreshSessions()', 1)[1].split(
        'let heartbeat = null;', 1
    )[0]
    assert 'const executing = item.busy && !item.approval_pending;' in rendered
    assert 'open.disabled = item.occupied || executing;' in rendered
    assert 'close.disabled = (item.occupied && !current) || executing;' in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize("os_access", ["read", "write"])
@pytest.mark.parametrize(("telemetry_enabled", "telemetry_granted"), [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("evidence_enabled, sub_runs_enabled", [(True, True), (True, False), (False, True), (False, False)])
@pytest.mark.parametrize("skills_mode", ["legacy", "enabled"])
@pytest.mark.parametrize("evidence_validation_enabled", [False, True])
async def test_cli_embedded_ui_startup_configuration_and_cleanup(
    monkeypatch, tmp_path, os_access, telemetry_enabled, telemetry_granted, evidence_enabled, sub_runs_enabled, skills_mode,
    evidence_validation_enabled, capsys,
):
    """Exercise the real --with-web-ui startup path without a networked LLM."""
    import sys
    import types

    from cli_agent.interfaces import cli
    from cli_agent.context import file_context
    from cli_agent.models import model_factory
    from cli_agent.platform import os_operations
    from cli_agent.interfaces import web_ui_api
    from cli_agent.interfaces import agent_api
    from cli_agent.platform import logging_setup

    monkeypatch.setattr(logging_setup, "configure_logging", lambda _config: None)
    telemetry_started = []
    from cli_agent.platform import telemetry as telemetry_module
    monkeypatch.setattr(telemetry_module, "configure_telemetry",
                        lambda cfg: telemetry_started.append(cfg))

    created = []
    shutdowns = []
    services = []
    opened = []
    previews = []
    model_calls = []
    preapprovals = []
    server_configs = []
    # Exercise fixed-port startup in one subset of the existing matrix and
    # preserve the automatic-port path in the other subset.
    requested_port = None
    if os_access == "write":
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            requested_port = probe.getsockname()[1]
    server_stopped = asyncio.Event()
    loop = asyncio.get_running_loop()

    class FakeSession:
        id = "initial-browser-session"
        async def approve(self, *_args):
            return True
        async def on_agent_event(self, *_args):
            return None
        async def _send_user_message(self, *_args):
            return None
        class Broker:
            async def show_mcp_user_message(self, *_args):
                return None
            def set_event_sender(self, sender):
                self.sender = sender
        def __init__(self):
            self.broker = self.Broker()

    class FakeAgent:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            created.append(self)

    class FakeService:
        def __init__(self, factory, **kwargs):
            self.factory = factory
            self.options = kwargs
            services.append(self)
            self.agent_session = FakeSession()
            self.agent = factory(self.agent_session)
        async def create(self):
            return self.agent_session
        async def shutdown(self):
            shutdowns.append(True)

    class FakeServer:
        def __init__(self, config):
            self.started = False
            self.should_exit = False
            self.config = config
        async def serve(self, *, sockets):
            assert len(sockets) == 1
            assert sockets[0].getsockname()[0] == "127.0.0.1"
            if requested_port is not None:
                assert sockets[0].getsockname()[1] == requested_port
            self.started = True
            await asyncio.wait_for(server_stopped.wait(), timeout=3)

    fake_uvicorn = types.SimpleNamespace(
        Config=lambda app, **options: server_configs.append((app, options)) or
        SimpleNamespace(app=app, **options),
        Server=FakeServer,
    )

    fake_model = object()
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr(agent_api, "AgentApiService", FakeService)
    monkeypatch.setattr(agent_api, "create_app", lambda svc, *, ui: ui)
    monkeypatch.setattr(file_context, "ContextFileCliAgent", FakeAgent)
    monkeypatch.setattr(model_factory, "create_model_client",
                        lambda *a, **kw: model_calls.append((a, kw)) or fake_model)
    monkeypatch.setattr(cli, "build_preapproval_callback",
                        lambda allowed, *, fallback: preapprovals.append(
                            (allowed, fallback)
                        ) or fallback)
    monkeypatch.setattr(web_ui_api.webbrowser if hasattr(web_ui_api, "webbrowser")
                        else __import__("webbrowser"), "open",
                        lambda url, **kwargs: (opened.append(url),
                                               loop.call_soon_threadsafe(server_stopped.set)))
    monkeypatch.setattr(
        os_operations.Workspace, "from_directory",
        lambda *a, **kw: previews.append((a, kw)) or object(),
    )
    args = SimpleNamespace(
        config=tmp_path / "cli-agent.toml",
        os_access=os_access, approve_tool=("safe__read",),
        debug=True, add_web_context=("https://example.org",),
        response_format="json", web_ui_port=requested_port,
    )
    from cli_agent.settings.config import AgentConfig, TelemetryConfig
    cfg = SimpleNamespace(
        logging=object(),
        telemetry=TelemetryConfig(enabled=telemetry_enabled),
        agent=AgentConfig(timezone="Europe/Berlin", evidence_enabled=evidence_enabled,
                          sub_runs_enabled=sub_runs_enabled,
                          evidence_validation_enabled=evidence_validation_enabled),
        model=SimpleNamespace(model="fake-model"),
        mcp_servers=(SimpleNamespace(name="os"),),
        okf=None, knowledge_vector=None,
    )
    if skills_mode == "enabled":
        from cli_agent.settings.config import SkillsConfig
        cfg.skills = SkillsConfig(enabled=True, paths=(tmp_path / "global-skills",))
        args.skill = ["development", "review"]
    admin = SimpleNamespace(
        network=object(), model_credentials=(),
        web=SimpleNamespace(providers=()), mcp=object(),
        telemetry_enabled=telemetry_granted,
    )
    # Cover both audit policy states independently of telemetry, using the
    # existing startup matrix rather than multiplying all its dimensions.
    import json
    from cli_agent.security import audit as audit_module
    from cli_agent.security.audit_remote import RemoteAuditConfig

    audit_enabled = os_access == "read"
    remote = RemoteAuditConfig(enabled=True, endpoint="https://collector.example/v1/logs")
    admin.security_audit_enabled = audit_enabled
    admin.security_audit_revision = "browser-test"
    admin.security_audit_remote = remote
    remote_records = []
    remote_configs = []
    monkeypatch.setattr(
        audit_module, "remote_audit_sink",
        lambda cfg: remote_configs.append(cfg) or SimpleNamespace(emit=remote_records.append),
    )
    await web_ui_api.run_web_ui_via_api(
        args=args, config=cfg, admin_config=admin,
        workspace=tmp_path, file_contexts=(),
        output_target=None, excluded_paths=(tmp_path / "secret",),
    )
    assert shutdowns == [True]
    from cli_agent.interfaces.session_persistence import SessionPersistence
    assert len(services) == 1
    assert isinstance(services[0].options["session_storage"], SessionPersistence)
    assert services[0].options["session_storage"].workspace == tmp_path.resolve()
    assert len(created) == 1
    if audit_enabled:
        assert remote_configs == [remote]
        assert isinstance(created[0]._security_audit, audit_module.SecurityAudit)
        audit_module.record_security_event(created[0], "tool_dispatch", "started")
        records = [json.loads(line) for line in remote_records]
        assert [record["event"] for record in records] == ["policy_active", "tool_dispatch"]
        assert all(record["policy_revision"] == "browser-test" for record in records)
        assert capsys.readouterr().err == "".join(remote_records)
    else:
        assert not hasattr(created[0], "_security_audit")
        assert remote_configs == remote_records == []
    assert created[0].args[1] is fake_model
    assert created[0].kwargs["workspace_access"] == os_access
    assert created[0].kwargs["response_format"] == "json"
    assert created[0].kwargs["agent_timezone"] == "Europe/Berlin"
    assert created[0].kwargs["evidence_enabled"] is evidence_enabled
    assert created[0].kwargs["evidence_validation_enabled"] is evidence_validation_enabled
    assert created[0].kwargs["sub_runs_enabled"] is sub_runs_enabled
    if skills_mode == "enabled":
        assert created[0].kwargs["skills"] == cfg.skills
        assert created[0].kwargs["initial_skills"] == ("development", "review")
    else:
        assert "skills" not in created[0].kwargs
        assert "initial_skills" not in created[0].kwargs
    assert created[0].telemetry_config.enabled is (telemetry_enabled and telemetry_granted)
    assert telemetry_started == [created[0].telemetry_config]
    assert cfg.telemetry.enabled is telemetry_enabled
    assert created[0].event_callback == preapprovals[0][1].__self__.on_agent_event
    assert preapprovals[0][0] == ("safe__read",)
    assert model_calls
    assert len(previews) == (1 if os_access == "write" else 0)
    assert opened and opened[0].startswith("http://127.0.0.1:")
    assert "#token=" in opened[0]
    assert server_configs[0][1]["host"] == "127.0.0.1"
    assert server_configs[0][1]["proxy_headers"] is False
    if requested_port is not None:
        assert server_configs[0][1]["port"] == requested_port
        assert server_configs[0][0]["origin"] == f"http://127.0.0.1:{requested_port}"
        assert opened[0].startswith(f"http://127.0.0.1:{requested_port}/#token=")


def test_api_backed_browser_javascript_syntax():
    """Validate the actual browser script; Python coverage cannot inspect it."""
    import shutil
    import subprocess

    from cli_agent.interfaces.web_ui_api import API_APP_JS

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run(
        [node, "--check", "--input-type=commonjs"],
        input=API_APP_JS, text=True, encoding="utf-8", capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_browser_tool_calls_display_all_statuses_and_survive_approval_resume():
    """Run the actual SSE parser and collapsible tool view in Node.js."""
    import shutil
    import subprocess

    from cli_agent.interfaces.web_ui_api import API_APP_JS

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    view = API_APP_JS.split("  function toolGroup() {", 1)[1].split(
        "  function setBusy(value) {", 1
    )[0]
    watcher = API_APP_JS.split("  async function watchRun(activeRun, response = null) {", 1)[1].split(
        "  // The server accepts at most", 1
    )[0]
    script = r'''
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.textContent = "";
  }
  append(...children) { this.children.push(...children); }
  appendChild(child) { this.append(child); }
}
const document = {
  documentElement: {lang: "de"},
  createElement: tag => new Element(tag)
};
const chat = new Element("chat");
let activeToolGroup = null;
let runId = "run-1";
const aguiMessages = [];
const emitted = [];
const emit = event => emitted.push(event);
const renderAnswer = async () => null;
const dismissApproval = () => {};
const api = () => { throw new Error("unexpected API request"); };
const crypto = {randomUUID: () => "new-message"};
''' + '  function toolGroup() {' + view + (
        '  async function watchRun(activeRun, response = null) {' + watcher
    ) + r'''
function stream(events) {
  const bytes = new TextEncoder().encode(
    events.map(event => "data: " + JSON.stringify(event) + "\n\n").join("")
  );
  let delivered = false;
  return {body: {getReader: () => ({
    read: async () => {
      if (delivered) return {done: true};
      delivered = true;
      return {done: false, value: bytes};
    },
    releaseLock: () => {}
  })}};
}
function assert(condition, message) {
  if (!condition) throw new Error(message);
}
(async () => {
  setToolDisplaySettings({
    os__write_file: false, "external__search": "Dokumente recherchieren",
    "external__other": {"de": "Weiteres Werkzeug", "en": "Other tool"}
  });
  const unsafeName = '<img src=x onerror=alert(1)>';
  await watchRun("run-1", stream([
    {type: "TOOL_CALL_START", toolCallId: "a", toolCallName: unsafeName},
    {type: "TOOL_CALL_START", toolCallId: "a", toolCallName: unsafeName},
    {type: "TOOL_CALL_START", toolCallId: "b", toolCallName: "os__write_file"},
    {type: "TOOL_CALL_START", toolCallId: "internal", toolCallName: "final_result"},
    {type: "TOOL_CALL_RESULT", toolCallId: "internal", content: "success"},
    {type: "TOOL_CALL_ARGS", toolCallId: "b", delta: "private-arguments"},
    {type: "TOOL_CALL_END", toolCallId: "a"},
    {type: "TOOL_CALL_RESULT", toolCallId: "a", content: "success"},
    {type: "RUN_FINISHED", outcome: {type: "interrupt", interrupts: [
      {id: "approval-1", toolCallId: "b", message: "Freigabe nötig"}
    ]}}
  ]));
  assert(chat.children.length === 1, "expected one collapsible group");
  assert(chat.children[0].tag === "details" && chat.children[0].open,
    "tool calls are not expandable");
  assert(activeToolGroup.calls.size === 3, "duplicate call counted twice or hidden call lost");
  assert(activeToolGroup.summary.textContent === "Tool-Aufrufe (1)", "hidden call counted");
  assert(activeToolGroup.rows.get("b").hidden, "configured hidden tool visible");
  assert(activeToolGroup.rows.get("internal").hidden, "internal output tool visible");
  assert(activeToolGroup.calls.get("b").dataset.toolName === "os__write_file", "canonical name lost");
  assert(activeToolGroup.list.children[0].children[0].textContent === unsafeName,
    "tool names must be inserted as textContent");
  assert(activeToolGroup.calls.get("a").textContent === "Erfolgreich", "missing success");
  assert(activeToolGroup.calls.get("b").textContent === "Freigabe nötig", "missing approval");
  assert(emitted.some(x => x.type === "approval_required" && x.toolCallId === "b"),
    "approval event lost tool call ID");
  assert(!JSON.stringify(chat).includes("private-arguments"), "tool arguments leaked into UI");

  await watchRun("run-2", stream([
    {type: "TOOL_CALL_RESULT", toolCallId: "b", content: "denied"},
    {type: "RUN_FINISHED"}
  ]));
  assert(activeToolGroup.calls.get("b").textContent === "Abgelehnt", "missing denial");
  assert(chat.children.length === 1, "approval continuation created a second group");

  activeToolGroup = null;  // A new user turn.
  await watchRun("run-3", stream([
    {type: "TOOL_CALL_START", toolCallId: "c", toolCallName: "external__search"},
    {type: "TOOL_CALL_RESULT", toolCallId: "c", content: "error"},
    {type: "TOOL_CALL_START", toolCallId: "d", toolCallName: "external__other"},
    {type: "TOOL_CALL_RESULT", toolCallId: "d", content: "private-tool-output"},
    {type: "RUN_FINISHED"}
  ]));
  assert(chat.children.length === 2, "new turn reused previous group");
  assert(activeToolGroup.rows.get("c").children[0].textContent === "Dokumente recherchieren", "configured label missing");
  assert(activeToolGroup.rows.get("d").children[0].textContent === "Weiteres Werkzeug", "locale label missing");
  assert(activeToolGroup.calls.get("c").textContent === "Fehler", "missing error");
  assert(activeToolGroup.calls.get("d").textContent === "Beendet", "unknown status leaked");
  assert(!JSON.stringify(chat).includes("private-tool-output"), "tool result leaked into UI");
  console.log("ok");
})().catch(error => {console.error(error); process.exitCode = 1;});
'''
    result = subprocess.run(
        [node, "-e", _browser_translation_shim() + script], text=True, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_browser_published_document_uses_authenticated_download_and_rejects_unsafe_urls():
    """Exercise document ContentParts and the download button in actual Node.js."""
    import shutil
    import subprocess
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    view = API_APP_JS.split("  function toolGroup() {", 1)[1].split(
        "  function setBusy(value) {", 1
    )[0]
    watcher = API_APP_JS.split("  async function watchRun(activeRun, response = null) {", 1)[1].split(
        "  // The server accepts at most", 1
    )[0]
    script = r'''
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.textContent = "";
    this.parentElement = null;
    this.listeners = {};
  }
  append(...children) {
    for (const child of children) {
      this.children.push(child);
      child.parentElement = this;
    }
  }
  appendChild(child) { this.append(child); }
  addEventListener(type, cb) { this.listeners[type] = cb; }
  click() { this.clicked = true; }
  remove() {}
  scrollIntoView() {}
}
const document = {createElement: tag => new Element(tag), body: new Element("body"),
  documentElement: {lang: "de"}
};
const chat = new Element("chat");
let activeToolGroup = null;
let runId = "run-1";
const aguiMessages = [];
const emitted = [];
const emit = event => emitted.push(event);
const renderAnswer = async () => null;
const dismissApproval = () => {};
const crypto = {randomUUID: () => "new-message"};
let requested = [];
const api = async url => {
  requested.push(url);
  return {blob: async () => new Blob(["example"])};
};
let revoked = [];
const URL = {createObjectURL: () => "blob:local", revokeObjectURL: u => revoked.push(u)};
const setTimeout = cb => { cb(); };
function assert(condition, message) { if (!condition) throw Error(message); }
''' + '  function toolGroup() {' + view + (
        '  async function watchRun(activeRun, response = null) {' + watcher
    ) + r'''
function stream(events) {
  const bytes = new TextEncoder().encode(
    events.map(event => "data: " + JSON.stringify(event) + "\n\n").join("")
  );
  let delivered = false;
  return {body: {getReader: () => ({
    read: async () => delivered ? {done: true} : (delivered = true, {done: false, value: bytes}),
    releaseLock: () => {}
  })}};
}
(async () => {
  setToolDisplaySettings({agent__publish_artifact: false});
  const url = "/threads/~dGhyZWFk/artifacts/" + "a".repeat(32);
  const documentPart = {
    type: "document", source: {type: "url", value: url, mimeType: "text/csv"},
    metadata: {filename: "report.csv"}
  };
  const events = [
    {type: "TOOL_CALL_START", toolCallId: "publish", toolCallName: "agent__publish_artifact"},
    {type: "TOOL_CALL_RESULT", toolCallId: "publish", content: [
      {type: "text", text: "Datei zum Download bereit."}, documentPart
    ]},
    {type: "TOOL_CALL_RESULT", toolCallId: "publish", content: [documentPart]},
    {type: "RUN_FINISHED"}
  ];
  await watchRun("run-1", stream(events));
  const row = activeToolGroup.list.children[0];
  assert(row.children.length === 3, "missing or duplicate download button");
  assert(!row.hidden && !activeToolGroup.details.hidden, "hidden tool suppressed a valid download");
  assert(activeToolGroup.summary.textContent === "Tool-Aufrufe (1)", "visible download not counted");
  const button = row.children[2];
  assert(button.textContent === "Herunterladen: report.csv", "wrong filename");
  assert(activeToolGroup.calls.get("publish").dataset.state === "success", "wrong status");
  await button.listeners.click();
  assert(requested.length === 1 && requested[0] === url, "download bypassed API");
  assert(document.body.children[0].download === "report.csv", "filename lost");
  assert(revoked[0] === "blob:local", "object URL not revoked");

  activeToolGroup = null;
  await watchRun("run-2", stream([
    {type: "TOOL_CALL_START", toolCallId: "unsafe", toolCallName: "agent__publish_artifact"},
    {type: "TOOL_CALL_RESULT", toolCallId: "unsafe", content: [
      {type: "document", source: {type: "url", value: "https://evil.invalid/file"},
       metadata: {filename: "report.csv"}},
      {type: "document", source: {type: "url", value: url},
       metadata: {filename: "../secret"}}
    ]},
    {type: "RUN_FINISHED"}
  ]));
  assert(activeToolGroup.list.children[0].children.length === 2, "unsafe download exposed");
  assert(activeToolGroup.details.hidden, "empty hidden-only tool group visible");
  assert(activeToolGroup.calls.get("unsafe").dataset.state === "finished", "unsafe result status");
  console.log("ok");
})().catch(error => {console.error(error); process.exitCode = 1;});
'''
    result = subprocess.run(
        [node, "-e", _browser_translation_shim() + script], text=True, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_cancelled_session_close_does_not_issue_delete_request():
    """Exercise the browser's real confirmation handler in Node.js."""
    import shutil
    import subprocess

    from cli_agent.interfaces.web_ui_api import API_APP_JS

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    start = API_APP_JS.index("  async function deleteUnusedSession(sid) {")
    end = API_APP_JS.index("  async function refreshSessions()", start)
    snippet = API_APP_JS[start:end]
    script = (
        'const window = {confirm: () => false};\n'
        'let calls = 0;\n'
        'async function api() { calls++; throw new Error("unexpected request"); }\n'
        + snippet +
        '\n(async () => {\n'
        ' await deleteUnusedSession("active-session");\n'
        ' if (calls !== 0) throw new Error("cancel attempted a request");\n'
        ' console.log("ok");\n'
        '})().catch(error => { console.error(error); process.exitCode = 1; });\n'
    )
    result = subprocess.run(
        [node, "-e", _browser_translation_shim() + script], text=True, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_approval_resume_rejection_preserves_dialog_and_allows_retry():
    """Run the real approval branch in Node: HTTP 429 must keep approval actionable."""
    import shutil
    import subprocess

    from cli_agent.interfaces.web_ui_api import API_APP_JS

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    dispatch = API_APP_JS.split('    if (msg.type === "approval_response") {', 1)[1].split(
        '\n  }\n\n  function processServerMessage', 1
    )[0]
    branch = '    if (msg.type === "approval_response") {' + dispatch
    view = API_APP_JS.split("  function toolGroup() {", 1)[1].split(
        "  function setBusy(value) {", 1
    )[0]
    script = '''
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.textContent = ""; }
  append(...children) { this.children.push(...children); }
  appendChild(child) { this.append(child); }
}
const document = {createElement: tag => new Element(tag)};
const chat = new Element("chat");
let activeToolGroup = null;
let pendingApprovalId = "approval-1";
let pendingApprovalToolCallId = "tool-1";
let approvalSubmitting = false;
let sessionId = "session-1";
let aguiMessages = [];
let runId = null;
let busy = true;
let pausedInterruptId = null;
let attempts = 0;
let closed = 0;
const buttons = [{disabled: false}, {disabled: false}];
const approval = {querySelectorAll: () => buttons};
const errors = [];
const addMessage = (_type, text) => errors.push(text);
const setBusy = value => { busy = value; };
const aguiInput = resume => ({messages: [], runId: "next-run", resume});
const api = async () => {
  attempts++;
  if (attempts === 1) throw new Error("HTTP 429");
  return {body: "accepted"};
};
const dismissApproval = () => {
  pendingApprovalId = null;
  pendingApprovalToolCallId = null;
  closed++;
};
const statusesAtWatch = [];
let streamFailure = false;
const watchRun = async () => {
  statusesAtWatch.push(activeToolGroup.calls.get("tool-1").dataset.state);
  if (streamFailure) finishPendingTools("error");
};
''' + '  function toolGroup() {' + view + '''
async function action(msg) {
''' + branch + '''
}
(async () => {
  toolStarted({toolCallId: "tool-1", toolCallName: "write"});
  setToolStatus("tool-1", "approval");
  await action({type:"approval_response",id:"approval-1",decision:"yes"});
  if (pendingApprovalId !== "approval-1" || !busy || closed || attempts !== 1)
    throw new Error("Rejected resume lost its interrupt");
  if (activeToolGroup.calls.get("tool-1").dataset.state !== "approval")
    throw new Error("Rejected resume changed the approval status");
  if (buttons.some(x => x.disabled)) throw new Error("Retry controls disabled");
  await action({type:"approval_response",id:"approval-1",decision:"no"});
  if (pendingApprovalId !== null || closed !== 1 || attempts !== 2)
    throw new Error("Retry did not complete");
  if (statusesAtWatch[0] !== "denied")
    throw new Error("Accepted denial left approval pending");
  if (errors.length !== 1 || !errors[0].includes("429"))
    throw new Error("Rejection not reported");
  // A second interrupt resumes without another TOOL_CALL_START. Its row
  // must become running before streaming so a stream error can finish it.
  pendingApprovalId = "approval-2";
  pendingApprovalToolCallId = "tool-1";
  setToolStatus("tool-1", "approval");
  streamFailure = true;
  await action({type:"approval_response",id:"approval-2",decision:"session"});
  if (statusesAtWatch[1] !== "running")
    throw new Error("Accepted approval did not restart the tool status");
  if (activeToolGroup.calls.get("tool-1").dataset.state !== "error")
    throw new Error("Stream failure left the resumed tool awaiting approval");
  console.log("ok");
})().catch(err => {console.error(err); process.exitCode=1;});
'''
    result = subprocess.run([node, "-e", _browser_translation_shim() + script], capture_output=True,
                            text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_approval_cancel_and_click_keep_interrupt_until_response():
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    handlers = API_APP_JS.split('approval.addEventListener("click"', 1)[1].split(
        'quit.addEventListener("click"', 1
    )[0]
    assert 'pendingApprovalId = null;' not in handlers
    assert 'approval.close();' not in handlers
    assert 'event.preventDefault();' in handlers
    assert 'approvalSubmitting' in handlers


@pytest.mark.asyncio
async def test_browser_index_uses_ui_configuration():
    from cli_agent.settings.config import UiConfig, UiButtonsConfig

    service = AgentApiService(lambda session: BrowserAgent(session))
    session = await service.create()
    ui = {
        "token": "browser-secret", "session_id": session.id,
        "registry": BrowserSessionRegistry(service, session.id),
        "origin": "http://127.0.0.1:9191",
        "info": {"model": "test", "workspace": "/workspace", "mcp_servers": []},
        "ui_config": UiConfig(
            title="Project Dashboard",
            default_language="de",
            buttons=UiButtonsConfig(new_session=False, language_selector=False),
        ),
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
        base_url="http://127.0.0.1:9191",
    ) as client:
        response = await client.get("/")
        assert response.status_code == 200
        assert "<title>Project Dashboard</title>" in response.text
        assert 'data-default-language="de"' in response.text
        assert 'data-language-selector="false"' in response.text
        assert 'id="new-session" hidden' in response.text
        assert "script-src 'self'" in response.headers["content-security-policy"]
    await service.shutdown()



@pytest.mark.asyncio
async def test_browser_ui_theme_assets_are_scoped_and_delivered_with_csp():
    from cli_agent.settings.config import UiConfig

    service = AgentApiService(lambda session: BrowserAgent(session))
    session = await service.create()
    ui = {
        "token": "browser-secret",
        "session_id": session.id,
        "registry": BrowserSessionRegistry(service, session.id),
        "origin": "http://127.0.0.1:9191",
        "info": {"model": "test", "workspace": "/workspace", "mcp_servers": []},
        "ui_config": UiConfig(theme="dark", stylesheets=("ui/branding.css", "ui/extra.css")),
        "ui_stylesheets": {
            "branding.css": ":root { --ui-accent: #abc; }",
            "extra.css": "header { border-radius: 0; }",
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
        base_url="http://127.0.0.1:9191",
    ) as client:
        page = await client.get("/")
        assert page.status_code == 200
        assert 'href="/assets/app.css"' in page.text
        from importlib.resources import files
        base_css = await client.get("/assets/app.css")
        assert base_css.status_code == 200
        assert base_css.headers["content-type"].startswith("text/css")
        assert base_css.headers["x-content-type-options"] == "nosniff"
        assert base_css.text == files("cli_agent.interfaces").joinpath(
            "static", "app.css",
        ).read_text(encoding="utf-8")
        assert 'href="/assets/themes/dark.css"' in page.text
        assert 'href="/assets/ui/branding.css"' in page.text
        assert 'href="/assets/ui/extra.css"' in page.text
        assert page.text.index("/assets/app.css") < page.text.index("/assets/themes/dark.css")
        assert page.text.index("/assets/themes/dark.css") < page.text.index("/assets/ui/branding.css")
        assert page.text.index("/assets/ui/branding.css") < page.text.index("/assets/ui/extra.css")
        for mode in ("bright", "dark"):
            response = await client.get(f"/assets/themes/{mode}.css")
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/css")
            assert response.headers["cache-control"] == "no-store"
            assert "style-src 'self'" in response.headers["content-security-policy"]
            assert "--ui-accent" in response.text
        custom = await client.get("/assets/ui/branding.css")
        assert custom.status_code == 200
        assert custom.text == ":root { --ui-accent: #abc; }"
        assert custom.headers["x-content-type-options"] == "nosniff"
        for path in ("/assets/themes/unknown.css", "/assets/ui/unknown.css", "/assets/ui/secrets.toml"):
            assert (await client.get(path)).status_code == 404
        assert (await client.get("/assets/ui/branding.css", headers={"Host": "evil.example"})).status_code == 403
        assert (await client.get("/assets/ui/branding.css", headers={"Origin": "https://example.com"})).status_code == 403
    await service.shutdown()


@pytest.mark.asyncio
async def test_local_ui_icon_route_only_serves_configured_image():
    from cli_agent.settings.config import UiConfig
    service = AgentApiService(lambda session: BrowserAgent(session))
    session = await service.create()
    data = b"image-bytes"
    ui = {
        "token": "browser-secret", "session_id": session.id,
        "registry": BrowserSessionRegistry(service, session.id),
        "origin": "http://127.0.0.1:9191",
        "info": {"model": "test", "workspace": "/workspace", "mcp_servers": []},
        "ui_config": UiConfig(icon="ui/logo.png"),
        "ui_icon_asset": ("logo.png", data, "image/png"),
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
        base_url="http://127.0.0.1:9191",
    ) as client:
        assert 'src="/assets/ui/icon/logo.png"' in (await client.get("/")).text
        response = await client.get("/assets/ui/icon/logo.png")
        assert response.status_code == 200
        assert response.content == data
        assert response.headers["content-type"].startswith("image/png")
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert "img-src 'self'" in response.headers["content-security-policy"]
        assert (await client.get("/assets/ui/icon/other.png")).status_code == 404
        assert (await client.get("/assets/ui/icon/logo.svg")).status_code == 404
        assert (await client.get("/assets/ui/icon/logo.png", headers={"Origin": "https://example.org"})).status_code == 403
    await service.shutdown()


@pytest.mark.asyncio
async def test_favicon_svg_and_project_icon_browser_assets():
    from cli_agent.settings.config import UiConfig

    service = AgentApiService(lambda session: BrowserAgent(session))
    session = await service.create()
    base_ui = {
        "token": "browser-secret",
        "session_id": session.id,
        "registry": BrowserSessionRegistry(service, session.id),
        "origin": "http://127.0.0.1:9191",
        "info": {"model": "test", "workspace": "/workspace", "mcp_servers": []},
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(service, ui={
            **base_ui, "ui_config": UiConfig(),
        })),
        base_url="http://127.0.0.1:9191",
    ) as client:
        response = await client.get("/assets/favicon.svg")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("image/svg+xml")
        assert response.headers["cache-control"] == "no-store"
        assert "script-src 'none'" in response.headers["content-security-policy"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert b"linearGradient" in response.content
        assert b"__CLI_AGENT_SYMBOL__" not in response.content
        assert (await client.get("/", headers={"Origin": "https://evil.example"})).status_code == 403
        assert (await client.get("/assets/favicon.svg", headers={"Origin": "https://evil.example"})).status_code == 403
        assert (await client.get("/assets/favicon.svg", headers={"Host": "evil.example"})).status_code == 403

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(service, ui={
            **base_ui, "ui_config": UiConfig(icon="<&>"),
        })),
        base_url="http://127.0.0.1:9191",
    ) as client:
        favicon = await client.get("/assets/favicon.svg")
        assert favicon.status_code == 200
        assert b"&lt;&amp;&gt;" in favicon.content
        assert b"__CLI_AGENT_SYMBOL__" not in favicon.content
        assert b"<&>" not in favicon.content

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(service, ui={
            **base_ui, "ui_config": UiConfig(icon="ui/logo.png"),
            "ui_icon_asset": ("logo.png", b"project-icon", "image/png"),
        })),
        base_url="http://127.0.0.1:9191",
    ) as client:
        page = await client.get("/")
        assert 'href="/assets/ui/icon/logo.png"' in page.text
        icon = await client.get("/assets/ui/icon/logo.png")
        assert icon.status_code == 200
        assert icon.content == b"project-icon"
        # The fallback route does not reveal a private project file.
        svg = await client.get("/assets/favicon.svg")
        assert svg.status_code == 200
        assert b"project-icon" not in svg.content
    await service.shutdown()


def test_web_ui_socket_rejects_an_active_listener():
    import socket

    from cli_agent.interfaces.web_ui_api import _bind_web_ui_socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as first:
        _bind_web_ui_socket(first, "127.0.0.1", 0)
        port = first.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as second:
            with pytest.raises(OSError):
                _bind_web_ui_socket(second, "127.0.0.1", port)


def test_web_ui_socket_reuses_port_after_active_close():
    import os
    import socket

    from cli_agent.interfaces.web_ui_api import _bind_web_ui_socket

    if os.name != "posix":
        pytest.skip("POSIX TCP TIME_WAIT / SO_REUSEADDR semantics")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as first:
        _bind_web_ui_socket(first, "127.0.0.1", 0)
        port = first.getsockname()[1]
        first.settimeout(3)
        with socket.create_connection(("127.0.0.1", port), timeout=3) as browser:
            conn, _ = first.accept()
            with conn:
                conn.shutdown(socket.SHUT_WR)
                assert browser.recv(1) == b""
                browser.shutdown(socket.SHUT_WR)
                conn.settimeout(3)
                assert conn.recv(1) == b""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as restarted:
        _bind_web_ui_socket(restarted, "127.0.0.1", port)
        assert restarted.getsockname() == ("127.0.0.1", port)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_ui_system_prompt_override_is_project_opt_in_and_session_local(enabled):
    from cli_agent.settings.config import UiConfig

    def factory(session):
        agent = BrowserAgent(session)
        agent.base_system_prompt = "Project default"
        return agent

    service = AgentApiService(factory)
    first = await service.create()
    second = await service.create()
    registry = BrowserSessionRegistry(service, first.id)
    registry.register(second.id)
    first_lease = registry.claim(first.id)
    second_lease = registry.claim(second.id)
    ui = {"token": "browser-secret", "origin": "http://127.0.0.1:9191",
          "registry": registry, "session_id": first.id, "info": {},
          "ui_config": UiConfig(allow_system_prompt_override=enabled)}
    headers = {**browser_headers(), "Origin": ui["origin"], "X-Cli-Agent-Lease": first_lease}
    other = {**headers, "X-Cli-Agent-Lease": second_lease}
    first_url = f"/ui/sessions/{first.id}/system-prompt"
    second_url = f"/ui/sessions/{second.id}/system-prompt"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
                                     base_url=ui["origin"]) as client:
            index = await client.get("/")
            assert ('id="edit-system-prompt"' in index.text) is enabled
            # Disabled routes cannot disclose or modify even an owned session.
            if not enabled:
                assert (await client.get(first_url, headers=headers)).status_code == 403
                assert (await client.patch(first_url, headers=headers, json={"prompt": "new"})).status_code == 403
                return
            assert (await client.get(first_url, headers=other)).status_code == 403
            assert (await client.patch(first_url, headers=other, json={"prompt": "new"})).status_code == 403
            assert (await client.get(first_url, headers={"Authorization": "Bearer " + service.token})).status_code == 403
            assert (await client.get(first_url, headers=headers)).json() == {"prompt": "Project default", "overridden": False}
            assert (await client.patch(first_url, headers=headers, json={"prompt": "Session A"})).json() == {"prompt": "Session A", "overridden": True}
            assert first.agent.base_system_prompt == "Session A"
            assert (await client.get(second_url, headers=other)).json() == {"prompt": "Project default", "overridden": False}
            assert (await client.patch(second_url, headers=other, json={"prompt": "Session B"})).status_code == 200
            first.ui_messages.append({"role": "user", "content": "old history"})
            assert (await client.post(f"/sessions/{first.id}/reset", headers=headers)).status_code == 200
            assert first.ui_messages == [] and first.agent.base_system_prompt == "Session A"
            first.ui_messages.append({"role": "user", "content": "keep me"})
            for invalid in ("", "  ", 42, "a" * (256 * 1024 + 1), "\x00"):
                assert (await client.patch(first_url, headers=headers, json={"prompt": invalid})).status_code == 400
            first._busy = True
            try:
                assert (await client.patch(first_url, headers=headers, json={"prompt": None})).status_code == 409
            finally:
                first._busy = False
            assert (await client.patch(first_url, headers=headers, json={"prompt": None})).json() == {"prompt": "Project default", "overridden": False}
            assert first.ui_messages == [{"role": "user", "content": "keep me"}]
            assert second.agent.base_system_prompt == "Session B"
            third = await service.create()
            assert third.agent.base_system_prompt == "Project default"
            assert third.system_prompt_snapshot()["overridden"] is False
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_browser_index_renders_only_once(monkeypatch):
    from cli_agent.interfaces import web_ui
    calls = []
    original = web_ui.render_index_html
    def counted(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(web_ui, 'render_index_html', counted)
    service = AgentApiService(BrowserAgent)
    session = await service.create()
    ui = {'token': 'browser-secret', 'session_id': session.id, 'registry': BrowserSessionRegistry(service, session.id), 'origin': 'http://127.0.0.1:9191', 'info': {}}
    try:
        app = create_app(service, ui=ui)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1:9191') as client:
            first = await client.get('/')
            second = await client.get('/')
            assert first.status_code == second.status_code == 200
            assert first.text == second.text
        assert len(calls) == 1
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_ui_evidence_crud_live_reads_busy_write_guard_and_lease(tmp_path):
    from cli_agent.state.product_evidence import ProductEvidenceSession
    from cli_agent.interfaces.session_persistence import SessionPersistence

    def factory(session):
        agent = BrowserAgent(session)
        agent.history = []
        agent._evidence_state = ProductEvidenceSession()
        return agent

    service = AgentApiService(factory, session_storage=SessionPersistence(tmp_path))
    first = await service.create()
    second = await service.create()
    state = first.agent._evidence_state
    state.register_result("private", tool_name="sensor", content="RAW-PRIVATE-RESULT")
    state.add_evidence({"id": "validated", "type": "observation", "statement": "Original",
                        "source_refs": ["S1"]})
    state.evidences["validated"]["validation_status"] = "supported"
    registry = BrowserSessionRegistry(service, first.id)
    registry.register(second.id)
    ui = {"token": "browser-secret", "origin": "http://127.0.0.1:9191",
          "registry": registry, "session_id": first.id, "info": {}}
    headers = {**browser_headers(), "Origin": ui["origin"], "X-Cli-Agent-Lease": registry.claim(first.id)}
    other = {**headers, "X-Cli-Agent-Lease": registry.claim(second.id)}
    url = f"/ui/sessions/{first.id}/evidences"
    edit = {"id": "validated", "type": "calculation", "statement": "<script>corrected</script>", "source_refs": ["S1"]}
    new = {"id": "human", "type": "hypothesis", "statement": "User premise", "source_refs": []}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
                                     base_url=ui["origin"]) as client:
            assert (await client.get(url, headers=other)).status_code == 403
            assert (await client.get(url, headers={"Authorization": "Bearer " + service.token})).status_code == 403
            assert (await client.patch(url, headers=other, json=edit)).status_code == 403
            data = (await client.get(url, headers=headers)).json()
            assert data["editable"] and data["evidences"][0]["validation_status"] == "supported"
            assert "RAW-PRIVATE-RESULT" not in str(data)
            assert (await client.get(url + "?source_ref=S1", headers=other)).status_code == 403
            assert (await client.get(url + "?source_ref=S1", headers={"Authorization": "Bearer " + service.token})).status_code == 403
            source = await client.get(url + "?source_ref=S1", headers=headers)
            assert source.status_code == 200 and source.headers["cache-control"] == "no-store"
            assert source.json()["content"] == "RAW-PRIVATE-RESULT"
            assert source.json()["available"] is True
            assert (await client.get(url + "?source_ref=S999", headers=headers)).status_code == 404
            assert (await client.get(url + "?source_ref=S1&offset=-1", headers=headers)).status_code == 400
            assert (await client.get(url + "?offset=1", headers=headers)).status_code == 400
            # A committed finding appears even while a run is in progress.
            first._busy = True
            try:
                state.add_evidence({"id": "live", "type": "observation", "statement": "Live",
                                    "source_refs": ["S1"]})
                live = (await client.get(url, headers=headers)).json()
                assert not live["editable"]
                assert {e["id"] for e in live["evidences"]} == {"validated", "live"}
                first.agent._coordinator_evidence_state = state
                child = ProductEvidenceSession()
                first.agent._evidence_state = child
                page_text = "😀" * 65_536 + "child-only"
                child.register_result("child", tool_name="sensor", content=page_text)
                child.register_result("missing", tool_name="sensor")
                child.add_evidence({"id": "child-only", "type": "observation", "statement": "Child", "source_refs": ["S1", "S2"]})
                first.agent._sub_runs = [{"id": "sub-private", "status": "running", "evidence_state": child}]
                try:
                    delegated = (await client.get(url, headers=headers)).json()
                    assert delegated == {**live, "sub_runs": ["sub-private"]}
                    child_url = url + "?run_id=sub-private"
                    local = (await client.get(child_url, headers=headers)).json()
                    assert not local["editable"] and [e["id"] for e in local["evidences"]] == ["child-only"]
                    assert "child-only" not in str(delegated)
                    assert "😀" not in str(local)
                    page = (await client.get(child_url + "&source_ref=S1", headers=headers)).json()
                    assert page["content"] == page_text[:65_536] and page["next_offset"] == 65_536
                    tail = (await client.get(child_url + "&source_ref=S1&offset=65536", headers=headers)).json()
                    assert tail["content"] == "child-only" and tail["next_offset"] is None and tail["previous_offset"] == 0
                    assert not (await client.get(child_url + "&source_ref=S2", headers=headers)).json()["available"]
                    assert (await client.get(url + "?run_id=sub-unknown&source_ref=S1", headers=headers)).status_code == 404
                    assert (await client.get(url + "?source_ref=S1", headers=headers)).json()["content"] == "RAW-PRIVATE-RESULT"
                    assert (await client.get(child_url + "&source_ref=S1", headers=other)).status_code == 403
                    assert (await client.patch(child_url, headers=headers, json=edit)).status_code == 400
                finally:
                    first.agent._evidence_state = state
                    del first.agent._coordinator_evidence_state
                for method, body in (("POST", new), ("PATCH", edit), ("DELETE", {"evidence_ids": ["live"]})):
                    assert (await client.request(method, url, headers=headers, json=body)).status_code == 409
            finally:
                first._busy = False
            first.agent._sub_runs[0]["status"] = "completed"
            finished = (await client.get(url + "?run_id=sub-private", headers=headers)).json()
            assert not finished["editable"] and finished["evidences"][0]["id"] == "child-only"
            assert (await client.patch(url + "?run_id=sub-private", headers=headers, json=new)).status_code == 400
            state.sync_evidence_sources()
            original_ref = state.evidence_source_refs["validated"]
            original_snapshot = (await client.get(url + "?source_ref=" + original_ref, headers=headers)).json()["content"]
            assert "Original" in original_snapshot
            # A pending approval/frontend response is not a manual-pause write window.
            first._pending_interrupt = {"id": "approval"}
            try:
                assert not (await client.get(url, headers=headers)).json()["editable"]
                assert (await client.patch(url, headers=headers, json=edit)).status_code == 409
            finally:
                first._pending_interrupt = None
            assert (await client.patch(url, headers=headers, json={**edit, "validation_status": "supported"})).status_code == 400
            assert (await client.patch(url, headers=headers, json={**edit, "source_refs": ["S99"]})).status_code == 400
            assert state.evidences["validated"]["validation_status"] == "supported"
            response = await client.patch(url, headers=headers, json=edit)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert state.evidences["validated"]["validation_status"] == "user_provided"
            assert state.evidences["validated"]["statement"] == edit["statement"]
            assert (await client.get(url + "?source_ref=" + original_ref, headers=headers)).json()["content"] == original_snapshot
            assert (await client.post(url, headers=headers, json=new)).status_code == 200
            assert (await client.post(url, headers=headers, json=new)).status_code == 400
            assert not second.agent._evidence_state.evidences
            # The existing persistence layer retains the user marker and source.
            saved = service.session_storage.save(first, "Manual")
            restored = service.session_storage.load(saved["id"])["evidence"]
            assert restored.evidences["human"]["validation_status"] == "user_provided"
            assert restored.evidences["human"]["tool_calls"][0]["call_id"] in restored.source_payloads
            assert (await client.request("DELETE", url, headers=headers, json={"evidence_ids": ["validated"]})).status_code == 200
            assert "validated" not in state.evidences
            first.agent._evidence_state = None
            assert not (await client.get(url, headers=headers)).json()["enabled"]
            assert (await client.post(url, headers=headers, json=new)).status_code == 409
    finally:
        await service.shutdown()


def test_evidence_browser_live_read_and_edit_controls():
    import shutil
    import subprocess
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    view = API_APP_JS.split("  function initializeEvidenceDialog() {", 1)[1].split(
        "  initializeEvidenceDialog();", 1)[0]
    script = r'''
const assert = require("node:assert/strict");
class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.events = {}; this.hidden = true;
    this.value = ""; this.textContent = ""; this.open = false; this.dataset = {};
    this.classList = {contains: () => false};
  }
  addEventListener(type, cb) { this.events[type] = cb; }
  append(...children) { this.children.push(...children); }
  replaceChildren() { this.children = []; }
  querySelectorAll(selector) { return this.children.flatMap(x =>
    [ ...(selector === "button[data-evidence-mutation]" && x.dataset.evidenceMutation ? [x] : []), ...x.querySelectorAll(selector) ]); }
  querySelector(selector) { return element(selector); }
  focus() {}
  scrollIntoView() {}
  set innerHTML(_) { throw Error("unsafe rendering"); }
}
const elements = new Map();
function element(selector) {
  if (!elements.has(selector)) elements.set(selector, new Element(selector));
  return elements.get(selector);
}
const document = {querySelector: element, createElement: tag => new Element(tag)};
const contextPanelEvidences = new Element("panel");
const contextTabEvidences = {hidden: false};
const contextRunSelect = {value: "main", options: [{value: "main"}, {value: "sub-1"}]};
const workingContextDialog = new Element("dialog");
let refreshEvidencePanel = () => {};
let refreshes = 0;
function requestWorkingContext() { refreshes++; }
let callback;
const window = {setInterval: cb => (callback = cb, 13), clearInterval: id => {
  assert.equal(id, 13); callback = null;
}, addEventListener() {}, confirm: () => true};
const t = key => key;
let busy = true;
let pausedInterruptId = null;
let sessionId = "owner";
const calls = [];
const record = {id: "finding", type: "observation", statement: "<img onerror=alert(1)>",
  validation_status: "supported", sources: [{ref: "S1", type: "read", label: ""}]};
let snapshot = {enabled: true, editable: false, evidences: [record], sources: record.sources, sub_runs: ["sub-1"]};
const content = "<script>alert(1)</script>";
async function api(path, method = "GET", body) {
  assert.ok(path.startsWith("/ui/sessions/owner/evidences"));
  calls.push({path, method, body});
  if (path.includes("source_ref=")) return {json: async () => ({ref: "S1", type: "read", available: true,
    content, offset: 0, total_chars: content.length, previous_offset: null, next_offset: null})};
  if (path.includes("run_id=sub-1")) return {json: async () => ({...snapshot, editable: false, evidences: [{...record, id: "child"}]})};
  return {json: async () => snapshot};
}
''' + "function initializeEvidenceDialog() {" + view + r'''
initializeEvidenceDialog();
const tick = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  workingContextDialog.open = true;
  refreshEvidencePanel();
  await tick();
  const list = element("#evidence-list");
  assert.equal(list.children[0].children[2].textContent, record.statement);
  assert.equal(element("#evidence-add").disabled, true);
  assert.ok(list.querySelectorAll("button[data-evidence-mutation]").every(x => x.disabled));
  list.children[0].children[3].children[0].events.click();
  await tick();
  assert.equal(element("#evidence-source-content").textContent, content);
  assert.ok(calls.at(-1).path.includes("run_id=main&source_ref=S1"));
  snapshot = {...snapshot, evidences: [record, {...record, id: "live"}]};
  callback(); await tick();
  assert.equal(list.children.length, 2);
  pausedInterruptId = "pause-id"; snapshot = {...snapshot, editable: true};
  callback(); await tick();
  assert.equal(element("#evidence-add").disabled, false);
  list.querySelectorAll("button[data-evidence-mutation]")[0].events.click();
  assert.equal(element("#evidence-id").disabled, true);
  assert.equal(element("#evidence-refs").value, "S1");
  element("#evidence-statement").value = "Corrected";
  element("#evidence-editor").events.submit({preventDefault() {}});
  await tick();
  assert.deepEqual(calls.at(-1), {path: "/ui/sessions/owner/evidences", method: "PATCH", body: {id: "finding", type: "observation", statement: "Corrected", source_refs: ["S1"]}});
  assert.equal(element("#evidence-editor").hidden, true);
  contextRunSelect.value = "sub-1";
  refreshEvidencePanel(); await tick();
  assert.equal(list.children[0].children[0].textContent, "child");
  assert.equal(element("#evidence-add").hidden, true);
  assert.equal(list.querySelectorAll("button[data-evidence-mutation]").length, 0);
  list.children[0].children[3].children[0].events.click(); await tick();
  assert.ok(calls.at(-1).path.includes("run_id=sub-1&source_ref=S1"));
  contextRunSelect.value = "planning";
  refreshEvidencePanel(); await tick();
  assert.equal(list.children.length, 0);
  assert.equal(element("#evidence-source-detail").hidden, true);
  assert.equal(element("#evidence-status").textContent, "evidence.noRunState");
  workingContextDialog.open = false;
  workingContextDialog.events.close();
  assert.equal(callback, null);
})().catch(error => {console.error(error); process.exitCode = 1;});
'''
    result = subprocess.run([node, "-"], input=script, text=True, encoding="utf-8",
                            capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_tool_display_actual_i18n_defaults_force_show_and_language_switch():
    import json
    import shutil
    import subprocess
    from cli_agent.interfaces.web_ui_api import API_APP_JS
    from cli_agent.interfaces.web_ui_locales import get_locale

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    view = API_APP_JS.split("  function toolGroup() {", 1)[1].split(
        "  function setBusy(value) {", 1
    )[0]
    context_tools = API_APP_JS.split("  function appendToolDefinition(container, definition) {", 1)[1].split(
        "  function renderContexts(contexts, okf) {", 1
    )[0]
    selection = API_APP_JS.split("  function renderSelectedWorkingMessages() {", 1)[1].split(
        '  contextRunSelect.addEventListener("change",', 1
    )[0]
    catalogs = json.dumps({lang: get_locale(lang) for lang in ("en", "de")}, ensure_ascii=False)
    script = "const catalogs = " + catalogs + ";\n" + r'''
const assert = require("node:assert/strict");
class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.dataset = {}; this.hidden = false;
  }
  append(...children) { this.children.push(...children); }
  appendChild(child) { this.append(child); }
  replaceChildren() { this.children = []; }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [
      ...(selector === "." + child.className ? [child] : []),
      ...child.querySelectorAll(selector)
    ]);
  }
  set innerHTML(_) { throw Error("unsafe tool name"); }
}
const document = {
  documentElement: {lang: "de"},
  createElement: tag => new Element(tag)
};
const chat = new Element("chat");
const workingToolsList = new Element("tools");
const runToolsList = new Element("run-tools");
const contextRunSelect = {value: "main"};
const workingMessagesJson = {textContent: ""};
const contextRestoredNote = {hidden: false};
const cleanupProcessingResult = {classList: {toggle() {}}, textContent: ""};
let currentContextPayload;
const sent = [];
const socket = {send: value => sent.push(JSON.parse(value))};
function stateToggleButton(name, enabled, callback) {
  const button = new Element("button");
  button.click = callback;
  return button;
}
let activeToolGroup = null;
const t = (key, values = {}) =>
  (catalogs[document.documentElement.lang][key] || catalogs.en[key] || key)
    .replace(/\{(\w+)\}/g, (match, name) => values[name] ?? match);
''' + '  function toolGroup() {' + view + "  function appendToolDefinition(container, definition) {" + context_tools + "  function renderSelectedWorkingMessages() {" + selection + r'''
setToolDisplaySettings({
  final_result: true, external__search: {de: "Recherche", en: "Research"},
  external__fixed: "<img onerror=alert(1)>",
  os__write_file: false, data__calculate: {en: "Custom English"}
});
function started(name, id = name) {
  toolStarted({toolCallId: id, toolCallName: name});
  return activeToolGroup.rows.get(id);
}
function label(name) {
  return activeToolGroup.rows.get(name).children[0].textContent;
}
const hidden = started("os__write_file");
assert.equal(hidden.hidden, true);
assert.equal(activeToolGroup.details.hidden, true);
started("os__read_file");
assert.equal(activeToolGroup.details.hidden, false);
assert.equal(label("os__read_file"), "Datei lesen");
assert.equal(activeToolGroup.calls.get("os__read_file").dataset.toolName, "os__read_file");
assert.equal(activeToolGroup.rows.get("os__read_file").children[0].title, "os__read_file");
assert.equal(started("final_result").hidden, false);
assert.equal(label("final_result"), "Ergebnis übermitteln");
started("external__search");
assert.equal(label("external__search"), "Recherche");
started("external__fixed");
assert.equal(label("external__fixed"), "<img onerror=alert(1)>");
started("external__unknown");
assert.equal(label("external__unknown"), "external__unknown");
started("constructor");
assert.equal(label("constructor"), "constructor");
started("a2a__specialist__ask");
assert.equal(label("a2a__specialist__ask"), "Agent specialist befragen");
started("skill__my_skill__search");
assert.equal(label("skill__my_skill__search"), "Skill my_skill: search");
started("data__calculate");
assert.equal(label("data__calculate"), "Berechnen"); // missing locale uses catalog
document.documentElement.lang = "en";
refreshToolNames(activeToolGroup.details);
assert.equal(label("os__read_file"), "Read file");
assert.equal(label("external__search"), "Research");
assert.equal(label("external__fixed"), "<img onerror=alert(1)>");
assert.equal(label("external__unknown"), "external__unknown");
assert.equal(label("data__calculate"), "Custom English");
assert.equal(label("final_result"), "Submit result");
assert.equal(label("a2a__specialist__ask"), "Ask agent specialist");
assert.equal(hidden.hidden, true);
assert.equal(activeToolGroup.visibleCount, 9);
// The diagnostic list neither relabels nor hides the same two tools.
renderTools([
  {name: "os__write_file", description: "Original write schema description", enabled: true},
  {name: "external__search", description: "Original search description", enabled: true}
]);
assert.equal(workingToolsList.children.length, 2);
assert.equal(workingToolsList.children[0].children[0].textContent, "os__write_file");
assert.equal(workingToolsList.children[1].children[0].textContent, "external__search");
assert.equal(workingToolsList.children[1].children[1].textContent, "Original search description");
workingToolsList.children[0].children[2].click();
assert.deepEqual(sent[0], {type: "tool_toggle", name: "os__write_file", enabled: false});
// Actual definitions from each phase are displayed without presentation filters.
const rawTool = name => ({type: "function", function: {name, description: "Unchanged",
  parameters: {type: "object", properties: {query: {type: "string"}}}}});
const main = rawTool("os__write_file"); // explicitly hidden in the chat above
const skill = rawTool("agent__activate_skill");
const evidence = rawTool("agent__add_evidence");
currentContextPayload = {messages: [{role: "system", content: "main"}], working_tools: [main, skill],
  planning_run: {id: "planning", status: "completed", messages: [], tools: [skill]},
  sub_runs: [{id: "sub-1", messages: [], tools: [evidence]}],
  knowledge_runs: [{id: "knowledge-1", messages: [], tools: [rawTool("okf__knowledge_read")]}],
  evidence_validation_runs: [{id: "validation-1", messages: []}],
  cleanup_runs: [{id: "cleanup-1", messages: []}]};
for (const [run, expected] of [["main", [main, skill]], ["planning", [skill]],
  ["sub-1", [evidence]], ["knowledge-1", currentContextPayload.knowledge_runs[0].tools]]) {
  contextRunSelect.value = run;
  renderSelectedWorkingMessages();
  assert.deepEqual(runToolsList.children.map(row => row.children[0].textContent),
    expected.map(tool => tool.function.name));
  for (const [index, row] of runToolsList.children.entries()) {
    assert.deepEqual(JSON.parse(row.children[1].children[0].children[1].textContent), expected[index]);
    assert.equal(row.children.length, 2); // historical tools are read-only
  }
}
for (const run of ["validation-1", "cleanup-1"]) {
  contextRunSelect.value = run;
  renderSelectedWorkingMessages();
  assert.equal(runToolsList.children[0].textContent, t("context.noTools"));
}
contextRunSelect.value = "main";
currentContextPayload.restored_preview = true;
renderSelectedWorkingMessages();
assert.equal(runToolsList.children[0].textContent, t("context.noModelRequest"));
// Current catalog: built-ins shown without a toggle; disabled MCP tool retained.
renderTools(currentToolRows([{name: main.function.name, enabled: false}], [skill]));
assert.deepEqual(workingToolsList.children.map(row => row.children[0].textContent),
  [skill.function.name, main.function.name]);
assert.equal(workingToolsList.children[0].children[2].textContent, t("context.toolReadOnly"));
assert.equal(workingToolsList.children[1].children[1].children[0].textContent, t("context.notOffered"));
workingToolsList.children[1].children[2].click();
assert.deepEqual(sent[1], {type: "tool_toggle", name: main.function.name, enabled: true});
// Visibility badges are separate from enable/disable state and exact schemas.
const discovery = {direct: [skill.function.name], activated: [main.function.name],
  deferred: [{name: "external__lookup", description: "<img onerror=alert(1)>"}]};
currentContextPayload.restored_preview = false;
currentContextPayload.working_tool_discovery = discovery;
currentContextPayload.sub_runs[0].tool_discovery = {direct: [], activated: [evidence.function.name],
  deferred: [{name: "worker__lookup", description: "Worker only"}]};
contextRunSelect.value = "main";
renderSelectedWorkingMessages();
assert.deepEqual(runToolsList.children.map(row => row.children[0].textContent),
  [main.function.name, skill.function.name, "external__lookup"]);
assert.equal(runToolsList.children[0].children[1].children[0].textContent, t("context.toolActivated"));
assert.equal(runToolsList.children[1].children[1].children[0].textContent, t("context.toolDirect"));
assert.equal(runToolsList.children[2].children[1].children[0].textContent, t("context.toolDeferred"));
assert.equal(runToolsList.children[2].children[1].textContent, "<img onerror=alert(1)>");
assert.equal(runToolsList.children[2].children[1].children.length, 1); // no schema
assert.deepEqual(JSON.parse(runToolsList.children[0].children[1].children[1].children[1].textContent), main);
contextRunSelect.value = "sub-1";
renderSelectedWorkingMessages();
assert.deepEqual(runToolsList.children.map(row => row.children[0].textContent),
  [evidence.function.name, "worker__lookup"]);
contextRunSelect.value = "planning";
renderSelectedWorkingMessages();
assert.deepEqual(runToolsList.children.map(row => row.children[0].textContent), [skill.function.name]);
renderTools(currentToolRows([{name: main.function.name, enabled: true}], [main, skill],
  {direct: [skill.function.name], activated: [], deferred: [{name: main.function.name, description: "Write"}]}));
assert.equal(workingToolsList.children[0].children[1].children[0].textContent, t("context.toolDeferred"));
workingToolsList.children[0].children[2].click();
assert.deepEqual(sent[2], {type: "tool_toggle", name: main.function.name, enabled: false});
document.documentElement.lang = "de";
contextRunSelect.value = "main";
renderSelectedWorkingMessages();
assert.equal(runToolsList.children[2].children[1].children[0].textContent, "Deferred (nur Katalog)");
console.log("ok");
'''
    # Both complete locale catalogs and the extracted UI code can exceed
    # Windows' CreateProcess command-line limit. Stream the test via stdin.
    result = subprocess.run([node, "--input-type=commonjs", "-"], input=script,
                            text=True, encoding="utf-8", capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


@pytest.mark.asyncio
async def test_tool_display_metadata_is_only_in_authenticated_browser_bootstrap():
    from cli_agent.settings.config import UiConfig

    service = AgentApiService(BrowserAgent)
    session = await service.create()
    settings = {
        "os__write_file": False,
        "external__search": {"de": '<img src=x onerror="alert(1)">', "en": "O'Reilly"},
    }
    origin = "http://127.0.0.1:9191"
    ui = {"token": "browser-secret", "origin": origin,
          "registry": BrowserSessionRegistry(service, session.id),
          "session_id": session.id, "info": {},
          "ui_config": UiConfig(tools=settings),
          "ui_template": '{% extends "cli_agent/index.html" %}'}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
            base_url=origin,
        ) as client:
            page = await client.get("/")
            assert page.status_code == 200
            assert "external__search" not in page.text
            assert "O'Reilly" not in page.text
            assert (await client.post("/ui/bootstrap", json={})).status_code == 401
            headers = {**browser_headers(), "Origin": origin}
            bootstrap = await client.post("/ui/bootstrap", json={}, headers=headers)
            assert bootstrap.status_code == 200
            assert bootstrap.json()["tool_display"] == settings
    finally:
        await service.shutdown()
