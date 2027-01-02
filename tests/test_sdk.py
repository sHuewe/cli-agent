"""SDK contract and task-bound lifecycle tests."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent.sdk import AgentBuilder
from cli_agent.settings.admin_config import AdminConfig
from cli_agent.security.network_policy import LOCAL_HOSTS


def test_sdk_defaults_ignore_system_admin_config(monkeypatch):
    def unexpected():
        raise AssertionError("SDK must not load system admin policy")
    monkeypatch.setattr("cli_agent.sdk.builder.load_admin_config", unexpected)
    agent = AgentBuilder().with_project_config(model="test").build()
    assert agent._policy == AdminConfig()
    assert agent._config.model.model == "test"


def test_sdk_model_retry_config_accepts_dataclass_roundtrip_and_explicit_policy():
    from dataclasses import asdict
    from cli_agent.models.model import ModelRetryPolicy
    from cli_agent.settings.config import ModelConfig

    policy = ModelRetryPolicy(max_attempts=3)
    agent = AgentBuilder().with_project_config(**asdict(ModelConfig(retry=policy))).build()
    assert agent._config.model.retry == policy
    agent = AgentBuilder().with_project_config(model="test", retry=policy).build()
    assert agent._config.model.retry == policy


def test_sdk_python_admin_policy_does_not_read_system(monkeypatch):
    def unexpected():
        raise AssertionError("SDK must not read system admin policy")
    monkeypatch.setattr("cli_agent.sdk.builder.load_admin_config", unexpected)
    agent = (AgentBuilder()
             .with_admin_config(model_allowed_hosts=["localhost", "api.example.com"])
             .with_project_config(model="gpt")
             .build())
    assert agent._policy.network.model_allowed_hosts == ("localhost", "api.example.com")
    assert agent._policy.network.mcp_allowed_hosts == LOCAL_HOSTS


def test_sdk_explicit_global_admin_policy(monkeypatch):
    monkeypatch.setattr("cli_agent.sdk.builder.load_admin_config",
                        lambda: AdminConfig())
    agent = AgentBuilder().with_admin_config().build()
    assert agent._policy == AdminConfig()


def test_sdk_explicit_admin_path_requires_existing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        AgentBuilder().with_admin_config(path=tmp_path / "missing.toml")


def test_sdk_rejects_unknown_or_malformed_policy_options():
    with pytest.raises(TypeError):
        AgentBuilder().with_admin_config(not_an_option=True)
    with pytest.raises(ValueError):
        AgentBuilder().with_admin_config(mcp_allowed_hosts=["https://bad.example"])
    with pytest.raises(ValueError):
        AgentBuilder().with_admin_config(mcp_allowed_hosts=["example.com", "example.com"])


def test_builder_agents_are_independent():
    builder = AgentBuilder().with_project_config(model="a")
    first = builder.build()
    second = builder.with_project_config(model="b").build()
    assert first._config.model.model == "a"
    assert second._config.model.model == "b"


def test_sdk_rejects_invalid_prompts():
    async def scenario():
        agent = AgentBuilder().build()
        with pytest.raises(RuntimeError):
            await agent.ask("hello")
        with pytest.raises(ValueError):
            await agent.ask("  ")
    asyncio.run(scenario())


def test_sdk_persistent_worker_preserves_agent_state(monkeypatch, tmp_path):
    created = []
    class FakeRuntime:
        def __init__(self):
            self.prompts = []
        async def __aenter__(self):
            created.append(self)
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            self.prompts.append(prompt)
            return str(len(self.prompts))

    def fake_prepare(opts, **kwargs):
        assert opts.workspace == tmp_path
        assert kwargs["admin_config"] == AdminConfig()
        return SimpleNamespace(agent=FakeRuntime())

    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent", fake_prepare)

    async def scenario():
        async with AgentBuilder().with_project_config(workspace=tmp_path).build() as agent:
            assert (await agent.ask("first")).answer == "1"
            assert (await agent.ask("second")).answer == "2"
        with pytest.raises(RuntimeError):
            await agent.ask("third")

    asyncio.run(scenario())
    assert len(created) == 1
    assert created[0].prompts == ["first", "second"]


def test_sdk_credential_dataclass_tuple_is_accepted():
    from cli_agent.settings.admin_config import ModelCredentialRule
    policy = (
        AgentBuilder()
        .with_admin_config(
            model_allowed_hosts=["localhost", "api.example.com"],
            model_credentials=[
                ModelCredentialRule(
                    provider="openai",
                    host="api.example.com",
                    allowed_api_key_envs=("OPENAI_API_KEY",),
                )
            ],
        )
        .build()
        ._policy
    )
    assert policy.model_credentials[0].allowed_api_key_envs == ("OPENAI_API_KEY",)


def test_sdk_builtin_mcp_uses_configless_mode_and_effective_pdf_limit(tmp_path):
    from cli_agent.platform.execution import (
        ExecutionDependencies, OneShotRunOptions, prepare_agent,
    )
    from cli_agent.settings.config import AppConfig
    captured = {}

    class FakeAgent:
        def __init__(self, _workspace, _model_client, servers, **kwargs):
            captured["servers"] = servers

    deps = ExecutionDependencies(
        load_config=lambda _path: (_ for _ in ()).throw(
            AssertionError("No project file should be loaded")
        ),
        load_admin_config=lambda: (_ for _ in ()).throw(
            AssertionError("No system policy should be loaded")
        ),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=FakeAgent,
    )
    prepared = prepare_agent(
        OneShotRunOptions(
            workspace=tmp_path,
            prompt="test",
            workspace_access="read",
            with_data=True,
        ),
        dependencies=deps,
        project_config=__import__("dataclasses").replace(
            AppConfig(), max_pdf_pages=217,
        ),
        admin_config=AdminConfig(),
    )
    servers = {s.name: s for s in prepared.config.mcp_servers}
    assert set(servers) == {"os", "data"}
    for server in servers.values():
        assert "--sdk-configless" in server.args
        assert "--config-file" not in server.args
    os_args = servers["os"].args
    assert os_args[os_args.index("--max-pdf-pages") + 1] == "217"


def test_sdk_named_knowledge_flag_on_runtime_and_effective_config(tmp_path):
    from cli_agent.platform.execution import ExecutionDependencies, OneShotRunOptions, prepare_agent
    from cli_agent.settings.config import AppConfig, KnowledgeConfig
    from dataclasses import replace
    captured = {}
    class FakeAgent:
        def __init__(self, _workspace, _model_client, _servers, **kwargs):
            captured.update(kwargs)

    deps = ExecutionDependencies(
        load_config=lambda _: (_ for _ in ()).throw(AssertionError("unexpected file load")),
        load_admin_config=lambda: (_ for _ in ()).throw(AssertionError("unexpected admin load")),
        configure_logging=lambda *_: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=FakeAgent,
    )
    config = replace(AppConfig(), knowledge=KnowledgeConfig(("os",)))
    prepare_agent(
        OneShotRunOptions(workspace=tmp_path, prompt="test"),
        dependencies=deps, project_config=config, admin_config=AdminConfig(),
    )
    assert captured["sdk_configless"] is True
    assert captured["knowledge_config"] == config.knowledge


def test_sdk_project_file_remains_protected_in_both_builtin_servers(tmp_path):
    from cli_agent.platform.execution import ExecutionDependencies, OneShotRunOptions, prepare_agent
    from cli_agent.settings.config import AppConfig
    captured = {}
    class FakeAgent:
        def __init__(self, _workspace, _model_client, servers, **kwargs):
            captured["servers"] = servers

    deps = ExecutionDependencies(
        load_config=lambda _: (_ for _ in ()).throw(AssertionError("unexpected file load")),
        load_admin_config=lambda: (_ for _ in ()).throw(AssertionError("unexpected admin load")),
        configure_logging=lambda *_: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=FakeAgent,
    )
    path = tmp_path / "project.toml"
    path.write_text("[model]\\nmodel = 'demo'\\n")
    prepare_agent(
        OneShotRunOptions(
            workspace=tmp_path, prompt="test", config_file=path,
            workspace_access="write", with_data=True,
        ),
        dependencies=deps, project_config=AppConfig(), admin_config=AdminConfig(),
    )
    servers = {s.name: s for s in captured["servers"]}
    for name in ("os", "data"):
        server = servers[name]
        assert "--config-file" not in server.args
        assert "--sdk-configless" in server.args
        args = list(server.literal_args)
        assert args[args.index("--protected-path") + 1] == str(path.resolve())


def test_sdk_cancel_active_ask_stops_runtime_and_keeps_session(monkeypatch, tmp_path):
    started = asyncio.Event()
    cancelled = asyncio.Event()
    calls = []
    class Runtime:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            calls.append(prompt)
            if prompt == "slow":
                started.set()
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            return "ok"
    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent",
                        lambda *_args, **_kwargs: SimpleNamespace(agent=Runtime()))

    async def scenario():
        async with AgentBuilder().with_project_config(workspace=tmp_path).build() as agent:
            task = asyncio.create_task(agent.ask("slow"))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(cancelled.wait(), timeout=2)
            result = await asyncio.wait_for(agent.ask("next"), timeout=2)
            assert result.answer == "ok"
    asyncio.run(scenario())
    assert calls == ["slow", "next"]


def test_sdk_cancelling_queued_request_does_not_interrupt_active(monkeypatch, tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []
    class Runtime:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            calls.append(prompt)
            if prompt == "first":
                entered.set()
                await release.wait()
            return "ok"
    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent",
                        lambda *_args, **_kwargs: SimpleNamespace(agent=Runtime()))
    async def scenario():
        async with AgentBuilder().with_project_config(workspace=tmp_path).build() as agent:
            first = asyncio.create_task(agent.ask("first"))
            await entered.wait()
            queued = asyncio.create_task(agent.ask("second"))
            await asyncio.sleep(0)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            release.set()
            assert (await asyncio.wait_for(first, 2)).answer == "ok"
            assert (await asyncio.wait_for(agent.ask("third"), 2)).answer == "ok"
    asyncio.run(scenario())
    assert calls == ["first", "third"]


def test_sdk_close_interrupts_active_request(monkeypatch, tmp_path):
    started = asyncio.Event()
    cancelled = asyncio.Event()
    class Runtime:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, _prompt):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise
    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent",
                        lambda *_args, **_kwargs: SimpleNamespace(agent=Runtime()))
    async def scenario():
        agent = AgentBuilder().with_project_config(workspace=tmp_path).build()
        await agent.start()
        task = asyncio.create_task(agent.ask("slow"))
        await started.wait()
        await asyncio.wait_for(agent.close(), 2)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled.is_set()
    asyncio.run(scenario())


def test_sdk_start_cancellation_interrupts_initializing_worker(monkeypatch, tmp_path):
    entered = asyncio.Event()
    interrupted = asyncio.Event()
    exited = asyncio.Event()

    class Runtime:
        async def __aenter__(self):
            entered.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                interrupted.set()
                raise
        async def __aexit__(self, *_):
            exited.set()

    monkeypatch.setattr(
        "cli_agent.sdk.agent.prepare_agent",
        lambda *_args, **_kwargs: SimpleNamespace(agent=Runtime()),
    )

    async def scenario():
        agent = AgentBuilder().with_project_config(workspace=tmp_path).build()
        startup = asyncio.create_task(agent.start())
        await asyncio.wait_for(entered.wait(), 2)
        startup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(startup, 2)
        assert interrupted.is_set()
        assert agent._worker_task is None
        with pytest.raises(RuntimeError):
            await agent.start()

    asyncio.run(scenario())


def test_sdk_close_during_startup_interrupts_worker(monkeypatch, tmp_path):
    entered = asyncio.Event()
    interrupted = asyncio.Event()

    class Runtime:
        async def __aenter__(self):
            entered.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                interrupted.set()
                raise
        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(
        "cli_agent.sdk.agent.prepare_agent",
        lambda *_args, **_kwargs: SimpleNamespace(agent=Runtime()),
    )

    async def scenario():
        agent = AgentBuilder().with_project_config(workspace=tmp_path).build()
        startup = asyncio.create_task(agent.start())
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(agent.close(), 2)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(startup, 2)
        assert interrupted.is_set()

    asyncio.run(scenario())


def test_sdk_close_before_worker_first_runs_settles_startup(monkeypatch, tmp_path):
    prepared = []

    class Runtime:
        async def __aenter__(self):
            prepared.append(True)
            return self

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(
        "cli_agent.sdk.agent.prepare_agent",
        lambda *_args, **_kwargs: SimpleNamespace(agent=Runtime()),
    )

    async def scenario():
        agent = AgentBuilder().with_project_config(workspace=tmp_path).build()
        real_worker = agent._worker
        wrapper_entered = asyncio.Event()
        release_worker = asyncio.Event()

        async def suspended_worker():
            # Deterministically keep _worker's body from running, including
            # its try/finally. asyncio.sleep(0) cannot guarantee this ordering.
            wrapper_entered.set()
            await release_worker.wait()
            await real_worker()

        agent._worker = suspended_worker
        startup = asyncio.create_task(agent.start())
        await asyncio.wait_for(wrapper_entered.wait(), timeout=2)
        assert agent._ready is not None and not agent._ready.done()

        await asyncio.wait_for(agent.close(), timeout=2)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(startup, timeout=2)
        assert agent._worker_task is None
        assert agent._ready.done()
        assert agent._closed

    asyncio.run(scenario())
    assert prepared == []


def test_sdk_tool_trace_and_events_are_per_run(monkeypatch, tmp_path):
    class Runtime:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            await self.event_callback("model_started", {"call_id": "m", "phase": "main"})
            await self.event_callback("model_finished", {"call_id": "m", "phase": "main", "status": "success"})
            await self.event_callback("tool_started", {"call_id": "t", "tool": "data__aggregate_data", "arguments": {"secret": "NEVER"}})
            await self.event_callback("tool_finished", {"call_id": "t", "tool": "data__aggregate_data", "status": "success", "result": "NEVER"})
            return prompt
    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent", lambda *_a, **_k: SimpleNamespace(agent=Runtime()))
    seen = []
    async def on_event(event):
        seen.append(event)
    async def scenario():
        async with AgentBuilder().with_project_config(workspace=tmp_path).with_event_callback(on_event).build() as agent:
            a = await agent.ask("first")
            b = await agent.ask("second")
            assert a.answer == "first" and b.answer == "second"
            assert len(a.tool_calls) == len(b.tool_calls) == 1
            assert a.tool_calls[0].name == "data__aggregate_data"
            assert a.tool_calls[0].status == "success"
            assert a.tool_calls[0].duration_ms >= 0
            assert a.events[0].type == "run_started"
            assert a.events[-1].type == "run_finished"
            assert a.events[0].run_id != b.events[0].run_id
            assert all("NEVER" not in repr(e) for e in a.events)
            await asyncio.sleep(0)
        assert seen
    asyncio.run(scenario())


def test_sdk_default_callback_prints_metadata_only(monkeypatch, tmp_path, capsys):
    from cli_agent.sdk.events import AgentEvent
    from cli_agent.sdk import default_event_callback
    default_event_callback(AgentEvent("tool_finished", "run", "os__read_file", "a", "success", duration_ms=25))
    output = capsys.readouterr().out
    assert "os__read_file" in output
    assert "success" in output
    assert "0.03 s" in output
    agent = AgentBuilder().with_default_event_callback(verbose=True).build()
    assert callable(agent._event_callback)


def test_sdk_approval_callback_is_separate_from_events():
    async def approve(tool, args):
        return tool == "os__write_file" and args.get("path") == "ok.txt"
    a = AgentBuilder().with_approval_callback(approve).build()
    assert a._options["approval_callback"] is approve


def test_runtime_rejects_non_boolean_approval_responses():
    from cli_agent.runtime.agent import CliAgent
    from cli_agent.settings.config import McpServerConfig
    class Model:
        pass
    async def scenario():
        agent = CliAgent(Path.cwd(), Model(), ())
        for value in ("no", "yes", "false", 1, None, {}, []):
            async def approval(_tool, _args, return_value=value):
                return return_value
            agent.approval_callback = approval
            assert await agent._approve_tool_call("os__write_file", {"path": "x"}) is False
        async def approved(_tool, _args):
            return True
        agent.approval_callback = approved
        assert await agent._approve_tool_call("os__write_file", {}) is True
        async def session(_tool, _args):
            return "session"
        agent.approval_callback = session
        assert await agent._approve_tool_call("os__write_file", {}) is True
        assert "os__write_file" in agent._session_approved_tools
    asyncio.run(scenario())


def test_sdk_usage_summary_handles_missing_provider_reports():
    from cli_agent.sdk.usage import summarize_usage, UsageSummary
    from cli_agent.models.model import TokenUsage
    usage = summarize_usage([
        TokenUsage(input_tokens=3, output_tokens=2, total_tokens=5),
        None,
    ])
    assert usage == UsageSummary(
        input_tokens=None, output_tokens=None, total_tokens=None,
        model_calls=2, reported_calls=1, unreported_calls=1,
    )
    assert summarize_usage([]).total_tokens == 0
    exact = summarize_usage([TokenUsage(4, 6, 10)])
    assert (exact.input_tokens, exact.output_tokens, exact.total_tokens) == (4, 6, 10)


def test_sdk_worker_commands_and_per_run_usage(monkeypatch, tmp_path):
    from cli_agent.models.model import TokenUsage
    from cli_agent.sdk.tools import ToolInfo
    calls = []
    class Model:
        def __init__(self):
            self.usage_history = []

    class Runtime:
        def __init__(self):
            self.model_client = Model()
            self.history = []
            self._active_servers = {"os", "data"}
            self._session_approved_tools = {"os__write_file"}
            self._disabled_tools = {"os__read_file"}
            self._okf_options = object()
            self._okf_enabled = True
            self._tool_routes = {}
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            self.history.append(prompt)
            self.model_client.usage_history.append(TokenUsage(7, 3, 10))
            calls.append(("ask", prompt))
            return prompt
        def reset_history(self):
            self.history.clear()
            calls.append(("reset_history",))
        def set_okf_enabled(self, *, enabled):
            self._okf_enabled = enabled
            return True
        def _model_tools(self):
            return [{"function": {"name": "agent__update_plan", "description": "Plan", "parameters": {"type": "object"}}}]
        async def disable_server(self, name):
            self._active_servers.discard(name)
            calls.append(("disable", name))
            return True
        async def enable_server(self, name):
            self._active_servers.add(name)
            calls.append(("enable", name))
            return True

    runtime = Runtime()
    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent",
                        lambda *_a, **_k: SimpleNamespace(agent=runtime))
    async def scenario():
        agent = AgentBuilder().with_project_config(workspace=tmp_path).build()
        async with agent:
            first = await agent.ask("one")
            assert first.usage.total_tokens == 10
            assert first.session_usage.total_tokens == 10
            second = await agent.ask("two")
            assert second.usage.total_tokens == 10
            assert second.session_usage.total_tokens == 20

            tools = await agent.list_tools()
            assert tools == (ToolInfo(
                "agent__update_plan", "agent", "Plan", {"type": "object"},
                enabled=True, approval_required=False,
            ),)
            assert await agent.disable_server("os")
            assert "os" not in runtime._active_servers

            await agent.reset_history()
            assert runtime.history == []
            assert runtime._session_approved_tools == {"os__write_file"}
            assert "os" not in runtime._active_servers
            third = await agent.ask("three")
            assert third.session_usage.total_tokens == 30

            await agent.reset()
            assert runtime.history == []
            assert runtime._session_approved_tools == set()
            assert runtime._disabled_tools == set()
            assert runtime._active_servers == {"os", "data"}
            fourth = await agent.ask("four")
            assert fourth.usage.total_tokens == 10
            assert fourth.session_usage.total_tokens == 10
    asyncio.run(scenario())
    assert ("disable", "os") in calls
    assert ("enable", "os") in calls


def test_sdk_server_control_is_serialized_behind_active_ask(monkeypatch, tmp_path):
    started = asyncio.Event()
    release = asyncio.Event()
    operations = []

    class Runtime:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            operations.append(("ask", prompt))
            started.set()
            await release.wait()
            return "done"
        async def disable_server(self, name):
            operations.append(("disable", name))
            return True

    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent",
                        lambda *_a, **_k: SimpleNamespace(agent=Runtime()))

    async def scenario():
        async with AgentBuilder().with_project_config(workspace=tmp_path).build() as agent:
            query = asyncio.create_task(agent.ask("slow"))
            await asyncio.wait_for(started.wait(), 2)
            disable = asyncio.create_task(agent.disable_server("os"))
            await asyncio.sleep(0)
            assert not disable.done()
            release.set()
            assert (await asyncio.wait_for(query, 2)).answer == "done"
            assert await asyncio.wait_for(disable, 2)
    asyncio.run(scenario())
    assert operations == [("ask", "slow"), ("disable", "os")]


def test_sdk_json_parsed_and_artifact_survives_cleanup(monkeypatch, tmp_path):
    from cli_agent.sdk import AgentArtifact

    class Store:
        def __init__(self):
            self.contents = {".cli-agent/data.csv": b"a,b\\n1,2\\n"}
        def read_registered(self, path):
            return self.contents[path]
    store = Store()

    class Runtime:
        response_format = "json"
        _result_artifacts = store
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            await self.event_callback("artifact_published", {
                "call_id": "p1", "id": "id", "path": ".cli-agent/data.csv",
                "filename": "data.csv", "mime_type": "text/csv",
            })
            return '{"ok": true, "count": 2}'

    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent",
                        lambda *_args, **_kwargs: SimpleNamespace(agent=Runtime()))

    async def scenario():
        async with AgentBuilder().with_project_config(workspace=tmp_path).build() as agent:
            first = await agent.ask("export")
            assert first.parsed == {"ok": True, "count": 2}
            assert len(first.artifacts) == 1
            artifact = first.artifacts[0]
            assert isinstance(artifact, AgentArtifact)
            assert artifact.name == "data.csv"
            assert artifact.path is None
            store.contents.clear()  # Simulate next ask removing temp MCP files
            assert artifact.read_bytes() == b"a,b\\n1,2\\n"
            target = artifact.save(tmp_path / "data.csv")
            assert target.read_bytes() == b"a,b\\n1,2\\n"
            with pytest.raises(FileExistsError):
                artifact.save(tmp_path / "data.csv")
    asyncio.run(scenario())


def test_sdk_state_snapshot_is_non_sensitive(monkeypatch, tmp_path):
    from cli_agent.sdk import SessionState
    from cli_agent.models.model import TokenUsage

    class Runtime:
        def __init__(self):
            self.history = [{"role": "user", "content": "VERY_PRIVATE"}]
            self._active_servers = {"os"}
            self._server_configs = {"os": object(), "data": object()}
            self.mcp_servers = ()
            self._session_approved_tools = {"os__write_file"}
            self._disabled_tools = {"os__delete_file"}
            self._okf_enabled = False
            self.model_client = SimpleNamespace(usage_history=[TokenUsage(2, 1, 3)])
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent",
                        lambda *_a, **_k: SimpleNamespace(agent=Runtime()))
    async def scenario():
        async with AgentBuilder().with_project_config(workspace=tmp_path).build() as agent:
            state = await agent.get_state()
            assert isinstance(state, SessionState)
            assert state.history_length == 1
            assert state.enabled_servers == ("os",)
            assert state.disabled_servers == ("data",)
            assert state.approved_tools == ("os__write_file",)
            assert "VERY_PRIVATE" not in repr(state)
    asyncio.run(scenario())

def test_sdk_add_context_is_serialized_and_stringifies_values(monkeypatch, tmp_path):
    class Runtime:
        def __init__(self):
            self._sdk_reference_contexts = []
            self.prompts = []
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            self.prompts.append((prompt, len(self._sdk_reference_contexts)))
            return "ok"
    runtime = Runtime()
    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent",
                        lambda *_a, **_k: SimpleNamespace(agent=runtime))

    async def scenario():
        async with AgentBuilder().with_project_config(workspace=tmp_path).build() as agent:
            assert await agent.add_context({"a": [1, 2]}, name="metrics") == "sdk:0"
            assert runtime._sdk_reference_contexts[0]["content"] == "{'a': [1, 2]}"
            assert runtime._sdk_reference_contexts[0]["label"] == "metrics"
            await agent.ask("use metrics")
            assert runtime.prompts[-1] == ("use metrics", 1)
            with pytest.raises(ValueError):
                await agent.add_context("")
            with pytest.raises(ValueError):
                await agent.add_context("x" * (128 * 1024 + 1))
    asyncio.run(scenario())


def test_sdk_context_payload_uses_untrusted_reference_layer():
    from cli_agent.context.file_context import ContextFileCliAgent
    from cli_agent.sdk.context import add_reference_context

    runtime = ContextFileCliAgent.__new__(ContextFileCliAgent)
    runtime._file_contexts = ()
    runtime._disabled_file_context_paths = set()
    runtime._web_contexts = []
    runtime._disabled_web_context_urls = set()
    runtime._server_untrusted_instructions = {}
    runtime._active_servers = set()
    runtime._agui_external_context = ()
    add_reference_context(runtime, "example data", "reference")
    payload = runtime._reference_context_payload(knowledge=None)
    assert payload["python_reference_contexts"] == [
        {"name": "reference", "content": "example data"}
    ]


def test_sdk_project_config_preserves_explicit_approval_callback():
    async def approve(tool, arguments):
        return "session"

    builder = AgentBuilder().with_approval_callback(approve)
    assert builder.with_project_config(model="test").build()._options["approval_callback"] is approve
    assert builder.with_project_config(workspace=".").build()._options["approval_callback"] is approve

    # An explicitly supplied callback overrides the previous callback.
    async def replacement(tool, arguments):
        return False

    assert builder.with_project_config(
        approval_callback=replacement,
    ).build()._options["approval_callback"] is replacement

    # Explicit None is a deliberate removal, not an omitted parameter.
    assert builder.with_project_config(
        approval_callback=None,
    ).build()._options["approval_callback"] is None


def test_sdk_runtime_originated_cancellation_settles_active_and_queued_requests(monkeypatch, tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()

    class Runtime:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            entered.set()
            await release.wait()
            raise asyncio.CancelledError("tool cancelled itself")

    monkeypatch.setattr(
        "cli_agent.sdk.agent.prepare_agent",
        lambda *_a, **_k: SimpleNamespace(agent=Runtime()),
    )

    async def scenario():
        agent = AgentBuilder().with_project_config(workspace=tmp_path).build()
        await agent.start()
        active = asyncio.create_task(agent.ask("call Python tool"))
        await asyncio.wait_for(entered.wait(), 2)
        queued = asyncio.create_task(agent.ask("second"))
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(RuntimeError, match="unerwartet abgebrochen"):
            await asyncio.wait_for(active, 2)
        with pytest.raises(RuntimeError, match="Agent beendet"):
            await asyncio.wait_for(queued, 2)
        await asyncio.wait_for(agent.close(), 2)

    asyncio.run(scenario())


def test_sdk_json_mode_preserves_local_command_status(monkeypatch, tmp_path):
    from cli_agent.platform.local_commands import classify_local_command

    class Runtime:
        response_format = "json"
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            local = classify_local_command(prompt)
            if local.is_local:
                return "Lokaler Befehl ausgeführt."
            return '{"ok": true}'

    monkeypatch.setattr(
        "cli_agent.sdk.agent.prepare_agent",
        lambda *_args, **_kwargs: SimpleNamespace(agent=Runtime()),
    )

    async def scenario():
        async with AgentBuilder().with_project_config(
            workspace=tmp_path, response_format="json",
        ).build() as agent:
            for prompt in (
                "tokens",
                "clear_web_context",
                "enable os",
                "disable os",
                "add_web_context https://example.com",
                "add_web_context",
                "add_web_contex https://example.com",
            ):
                result = await agent.ask(prompt)
                assert result.answer == "Lokaler Befehl ausgeführt."
                assert result.parsed is None
            result = await agent.ask("enable this feature in JSON")
            assert result.parsed == {"ok": True}
            assert result.answer == '{"ok": true}'

    asyncio.run(scenario())


def test_sdk_synchronous_event_callback_does_not_block_loop_and_preserves_order(monkeypatch, tmp_path):
    import threading

    started = threading.Event()
    release = threading.Event()
    seen = []
    event_loop_thread = []

    class Runtime:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            await self.event_callback("tool_started", {"call_id": "1", "tool": "python__example"})
            await self.event_callback("tool_finished", {"call_id": "1", "tool": "python__example"})
            return prompt

    def callback(event):
        seen.append((event.type, threading.get_ident()))
        if event.type == "run_started":
            started.set()
            assert release.wait(timeout=2), "callback was not released"

    monkeypatch.setattr(
        "cli_agent.sdk.agent.prepare_agent",
        lambda *_args, **_kwargs: SimpleNamespace(agent=Runtime()),
    )

    async def scenario():
        event_loop_thread.append(threading.get_ident())
        async with (
            AgentBuilder()
            .with_project_config(workspace=tmp_path)
            .with_event_callback(callback)
            .build()
        ) as agent:
            result = await asyncio.wait_for(agent.ask("hello"), 2)
            assert result.answer == "hello"
            # This timer would not run if a sync callback blocked asyncio.
            await asyncio.wait_for(asyncio.to_thread(started.wait, 2), 2)
            await asyncio.wait_for(asyncio.sleep(0.01), 0.5)
            release.set()
            # Drain the event consumer before the agent's context closes.
            for _ in range(50):
                if len(seen) >= 4:
                    break
                await asyncio.sleep(0.01)
    asyncio.run(scenario())

    assert [event for event, _ in seen] == [
        "run_started", "tool_started", "tool_finished", "run_finished",
    ]
    assert all(tid != event_loop_thread[0] for _, tid in seen)


def test_sdk_legacy_okf_configuration_rejected(tmp_path):
    from cli_agent.settings.config import OkfConfig
    with pytest.raises(ValueError, match="migrate to named"):
        AgentBuilder().with_project_config(workspace=tmp_path, okf=OkfConfig(repository="knowledge"))


def test_sdk_default_project_config_retains_path_for_named_knowledge(monkeypatch, tmp_path):
    from cli_agent.settings.config import AppConfig, KnowledgeConfig
    from dataclasses import replace
    default_file = tmp_path / "config.toml"
    default_file.write_text('[knowledge]\nmcp_servers = ["os"]\n')
    monkeypatch.setattr("cli_agent.sdk.builder.default_config_file", lambda: default_file)
    monkeypatch.setattr(
        "cli_agent.sdk.builder.load_config",
        lambda path=None: replace(AppConfig(), knowledge=KnowledgeConfig(("os",))),
    )
    loaded = AgentBuilder().with_project_config().build()
    assert loaded._config_path == default_file
    configless = AgentBuilder().with_project_config(workspace=tmp_path, knowledge=KnowledgeConfig(("os",))).build()
    assert configless._config_path is None


def test_sdk_inline_system_prompt_precedence_and_snapshot(tmp_path):
    builder = AgentBuilder().with_project_config(model="test")
    initial = builder.with_system_prompt("First inline").build()
    assert initial._system_prompt_override == "First inline"

    # A configless project without a file-backed prompt preserves the override.
    no_file = builder.with_project_config(model="other").build()
    assert no_file._system_prompt_override == "First inline"

    updated = builder.with_system_prompt("Second inline").build()
    assert updated._system_prompt_override == "Second inline"
    assert initial._system_prompt_override == "First inline"

    file_backed = builder.with_project_config(system_prompt="style.md").build()
    assert file_backed._system_prompt_override is None
    assert file_backed._config.agent.system_prompt == "style.md"

    last_inline = builder.with_system_prompt("Third inline").build()
    assert last_inline._system_prompt_override == "Third inline"
    assert last_inline._config.agent.system_prompt == "style.md"

    cleared = builder.with_project_config(system_prompt=None).build()
    assert cleared._system_prompt_override is None
    assert cleared._config.agent.system_prompt is None


def test_sdk_file_config_prompt_replaces_prior_inline(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('[agent]\nsystem_prompt = "official.md"\n', encoding="utf-8")
    builder = AgentBuilder().with_system_prompt("inline")
    actual = builder.with_project_config(path=config).build()
    assert actual._system_prompt_override is None
    assert actual._config.agent.system_prompt == "official.md"


def test_sdk_inline_system_prompt_validations():
    with pytest.raises(ValueError, match="nonempty"):
        AgentBuilder().with_system_prompt("")
    with pytest.raises(ValueError, match="nonempty"):
        AgentBuilder().with_system_prompt(" \n")
    with pytest.raises(ValueError, match="nonempty"):
        AgentBuilder().with_system_prompt(None)
    with pytest.raises(ValueError, match="NUL"):
        AgentBuilder().with_system_prompt("unsafe\x00value")
    with pytest.raises(ValueError, match="size limit"):
        AgentBuilder().with_system_prompt("x" * (256 * 1024 + 1))
    with pytest.raises(ValueError, match="nonempty filename"):
        AgentBuilder().with_project_config(system_prompt="")
    with pytest.raises(TypeError, match="Unbekannte Projekt-Optionen"):
        AgentBuilder().with_project_config(unknown_prompt=True)


def test_sdk_inline_prompt_reaches_runtime_without_loading_file(monkeypatch, tmp_path):
    """Exercise the actual host prompt selection and runtime handoff."""
    from cli_agent.platform import execution
    import cli_agent.settings.project_config as project_config

    calls = []
    captured = []

    def fake_reader(workspace, name):
        calls.append((workspace, name))
        return "From file"

    class FakeRuntime:
        def __init__(self, workspace, model_client, servers, **kwargs):
            captured.append(kwargs["system_prompt"])

    monkeypatch.setattr(project_config, "read_project_system_prompt", fake_reader)
    sdk = AgentBuilder().with_project_config(
        model="test", system_prompt="system.md",
    ).build()
    deps = execution.ExecutionDependencies(
        load_admin_config=AdminConfig,
        configure_logging=lambda *args, **kwargs: None,
        create_model_client=lambda *args, **kwargs: object(),
        agent_type=FakeRuntime,
    )
    options = execution.OneShotRunOptions(workspace=tmp_path, prompt="work")

    execution.prepare_agent(
        options, dependencies=deps, project_config=sdk._config,
        admin_config=sdk._policy, system_prompt_override="Inline SDK prompt",
    )
    assert captured == ["Inline SDK prompt"]
    assert calls == []

    execution.prepare_agent(
        options, dependencies=deps, project_config=sdk._config,
        admin_config=sdk._policy,
    )
    assert captured == ["Inline SDK prompt", "From file"]
    assert calls == [(tmp_path.resolve(), "system.md")]



def test_sdk_tool_trace_opt_in_captures_bounded_redacted_arguments(monkeypatch, tmp_path):
    class Runtime:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def ask(self, prompt):
            recorder = getattr(self, "_sdk_tool_argument_recorder", None)
            if recorder is not None:
                recorder("tool-1", {
                "query": "authentication", "password": "SECRET",
                "nested": [{"api_key": "SECRET2", "safe": 123}],
                "internal_reference": "HIDDEN",
                })
            await self.event_callback("tool_started", {
                "tool": "knowledge__search", "call_id": "tool-1",
            })
            await self.event_callback("tool_finished", {
                "tool": "knowledge__search", "call_id": "tool-1",
                "status": "success",
            })
            return prompt

    monkeypatch.setattr(
        "cli_agent.sdk.agent.prepare_agent",
        lambda *_a, **_k: SimpleNamespace(agent=Runtime()),
    )
    received = []

    async def on_event(event):
        received.append(event)

    async def scenario():
        builder = (AgentBuilder().with_project_config(workspace=tmp_path)
                   .with_event_callback(on_event))
        # No arguments by default, even when runtime tries to report them.
        default = builder.build()
        async with default:
            result = await default.ask("default")
            assert result.tool_calls[0].input_parameters is None
            assert not result.tool_calls[0].arguments_truncated

        traced_builder = builder.with_tool_trace(
            include_arguments=True, redact_keys=("internal_reference",)
        )
        first = traced_builder.build()
        assert first._tool_trace_include_arguments
        assert not default._tool_trace_include_arguments
        async with first:
            result = await first.ask("traced")
            call = result.tool_calls[0]
            assert call.input_parameters == {
                "query": "authentication",
                "password": "[REDACTED]",
                "nested": [{"api_key": "[REDACTED]", "safe": 123}],
                "internal_reference": "[REDACTED]",
            }
            assert call.arguments_truncated is False
            assert "SECRET" not in repr(result.events)
        assert "SECRET" not in repr(received)
        assert "authentication" not in repr(received)

        # A later builder mutation must not affect built agents.
        traced_builder.with_tool_trace(include_arguments=False)
        assert first._tool_trace_include_arguments is True

    asyncio.run(scenario())


def test_sdk_tool_trace_validations_and_limits():
    from cli_agent.sdk.tool_trace import ToolArgumentCollector

    with pytest.raises(TypeError):
        AgentBuilder().with_tool_trace(include_arguments="yes")
    with pytest.raises(TypeError):
        AgentBuilder().with_tool_trace(include_arguments=True, redact_keys="key")
    with pytest.raises(ValueError):
        AgentBuilder().with_tool_trace(include_arguments=True, redact_keys=("",))

    collector = ToolArgumentCollector()
    collector.record("oversize", {"text": "x" * 9000})
    assert collector.pop("oversize") == (None, True)

    collector.record("non-json", "not valid json")
    assert collector.pop("non-json") == (None, True)

    collector.record("normal", {"query": "a", "authorization": "Bearer secret"})
    arguments, truncated = collector.pop("normal")
    assert arguments == {"query": "a", "authorization": "[REDACTED]"}
    assert truncated is False

    # The cap is lifetime-per-run, not just the current number of pending calls.
    for index in range(257):
        collector.record(f"call-{index}", {})
        collector.pop(f"call-{index}")
    assert collector.total_records <= 256
    assert collector.pop("never-recorded-after-cap") == (None, True)

    oversized_nested = ToolArgumentCollector()
    oversized_nested.record("large", {"nested": ["x" * 9000]})
    assert oversized_nested.pop("large") == (None, True)


def test_sdk_tool_trace_redaction_never_changes_runtime_payload():
    from cli_agent.sdk.tool_trace import ToolArgumentCollector
    collector = ToolArgumentCollector(extra_redact_keys=("document_body",))
    original = {
        "document_body": ["secret", "nested"],
        "nested": {"client_secret": "S3", "foo": "bar"},
    }
    collector.record("1", original)
    sanitized, truncated = collector.pop("1")
    assert sanitized == {
        "document_body": "[REDACTED]",
        "nested": {"client_secret": "[REDACTED]", "foo": "bar"},
    }
    assert original["document_body"] == ["secret", "nested"]
    assert original["nested"]["client_secret"] == "S3"
    assert not truncated


def test_sdk_accepts_and_snapshots_tool_limits_and_allowlist():
    names = ["os_analyze_image", "vector__knowledge_search"]
    agent = AgentBuilder().with_project_config(
        tool_allowlist=names, max_tool_calls=3, max_additional_knowledge_calls=0,
    ).build()
    names.clear()
    assert agent._options["tool_allowlist"] == ("os_analyze_image", "vector__knowledge_search")
    assert agent._options["max_tool_calls"] == 3
    assert agent._options["max_additional_knowledge_calls"] == 0


@pytest.mark.parametrize("key", ["max_tool_calls", "max_additional_knowledge_calls"])
@pytest.mark.parametrize("value", [-1, True, 1.5, "2"])
def test_sdk_rejects_invalid_tool_limits(key, value):
    with pytest.raises(ValueError):
        AgentBuilder().with_project_config(**{key: value})


def test_sdk_rejects_string_tool_allowlist():
    with pytest.raises(ValueError):
        AgentBuilder().with_project_config(tool_allowlist="os_analyze_image")


def test_sdk_mcp_tool_timeout_project_option_reaches_runtime(tmp_path):
    from cli_agent.platform.execution import ExecutionDependencies, OneShotRunOptions, prepare_agent
    from cli_agent.settings.admin_config import AdminConfig

    built = AgentBuilder().with_project_config(workspace=tmp_path, mcp_tool_timeout=900).build()
    assert built._config.agent.mcp_tool_timeout == 900
    captured = {}

    class FakeAgent:
        def __init__(self, _workspace, _client, _servers, **kwargs):
            captured.update(kwargs)

    deps = ExecutionDependencies(
        configure_logging=lambda *_: None,
        create_model_client=lambda *_a, **_k: object(),
        agent_type=FakeAgent,
    )
    prepare_agent(
        OneShotRunOptions(workspace=tmp_path, prompt="test"),
        dependencies=deps, project_config=built._config, admin_config=AdminConfig(),
    )
    assert captured["mcp_tool_timeout"] == 900

    for value in (0, -1, True, float("inf"), float("nan"), "900"):
        with pytest.raises(ValueError, match="agent.mcp_tool_timeout"):
            AgentBuilder().with_project_config(mcp_tool_timeout=value)


def test_sdk_planning_project_options_reach_runtime(tmp_path):
    from cli_agent.platform.execution import ExecutionDependencies, OneShotRunOptions, prepare_agent
    from cli_agent.settings.admin_config import AdminConfig

    built = AgentBuilder().with_project_config(
        workspace=tmp_path, planning_enabled=True, max_planning_tool_calls=3,
    ).build()
    assert built._config.agent.planning_enabled is True
    assert built._config.agent.max_planning_tool_calls == 3
    captured = {}

    class FakeAgent:
        def __init__(self, _workspace, _client, _servers, **kwargs):
            captured.update(kwargs)

    deps = ExecutionDependencies(
        configure_logging=lambda *_: None,
        create_model_client=lambda *_a, **_k: object(),
        agent_type=FakeAgent,
    )
    prepare_agent(
        OneShotRunOptions(workspace=tmp_path, prompt="test"),
        dependencies=deps, project_config=built._config, admin_config=AdminConfig(),
    )
    assert captured["planning_enabled"] is True
    assert captured["max_planning_tool_calls"] == 3
    with pytest.raises(ValueError, match="agent.planning_enabled"):
        AgentBuilder().with_project_config(planning_enabled="true")


@pytest.mark.parametrize("with_roles", [False, True])
def test_sdk_agent_override_preserves_role_exclusions(tmp_path, with_roles):
    # The builder validates asdict(config.agent), which preserves tuples.
    path = tmp_path / "config.toml"
    path.write_text(
        '[agent.main]\nexclude_mcp = ["energy", "climate"]\n'
        '[agent.sub_run]\nexclude_mcp = ["os"]\n'
        if with_roles else "[agent]\n",
        encoding="utf-8",
    )
    built = AgentBuilder().with_project_config(
        path=path, workspace=tmp_path, planning_enabled=True,
    ).build()
    assert built._config.agent.planning_enabled is True
    assert built._config.agent.main.exclude_mcp == (("energy", "climate") if with_roles else ())
    assert built._config.agent.sub_run.exclude_mcp == (("os",) if with_roles else ())

@pytest.mark.parametrize("override,expected", [(None, 10), (0, 0), (3, 3)])
def test_sdk_additional_knowledge_limit_uses_config_unless_overridden(tmp_path, override, expected):
    from cli_agent.platform.execution import ExecutionDependencies, OneShotRunOptions, prepare_agent
    from cli_agent.settings.admin_config import AdminConfig

    path = tmp_path / "config.toml"
    path.write_text("[agent]\nmax_additional_knowledge_calls = 10\n", encoding="utf-8")
    built = AgentBuilder().with_project_config(
        path=path, workspace=tmp_path, max_additional_knowledge_calls=override,
    ).build()
    assert built._config.agent.max_additional_knowledge_calls == 10
    captured = {}

    class FakeAgent:
        def __init__(self, _workspace, _client, _servers, **kwargs):
            captured.update(kwargs)

    deps = ExecutionDependencies(
        configure_logging=lambda *_: None,
        create_model_client=lambda *_a, **_k: object(),
        agent_type=FakeAgent,
    )
    prepare_agent(
        OneShotRunOptions(
            workspace=tmp_path, prompt="test", config_file=path,
            max_additional_knowledge_calls=built._options.get("max_additional_knowledge_calls"),
        ),
        dependencies=deps, project_config=built._config, admin_config=AdminConfig(),
    )
    assert captured["max_additional_knowledge_calls"] == expected


def test_sdk_telemetry_admin_override_is_explicit_and_boolean():
    assert not AgentBuilder().build()._policy.telemetry_enabled
    assert AgentBuilder().with_admin_config(telemetry_enabled=True).build()._policy.telemetry_enabled
    with pytest.raises(ValueError, match="telemetry_enabled"):
        AgentBuilder().with_admin_config(telemetry_enabled=1)
    with pytest.raises(TypeError):
        AgentBuilder().with_project_config(telemetry_enabled=True)


def test_sdk_trusted_mcp_dataclasses_round_trip_through_strict_admin_schema():
    from cli_agent.settings.admin_config import TrustedMcpServer, TrustedMcpToolApproval

    approval = TrustedMcpToolApproval(name="search", contract_sha256="sha256:" + "a" * 64)
    servers = (
        TrustedMcpServer(
            name="local", transport="stdio", command="{python}",
            args=("probe.py",), env=(("PROBE_MODE", "safe"),),
            required_workspace_access="read", trust_instructions=True,
            auto_approve_tools=(approval,),
        ),
        TrustedMcpServer(
            name="remote", transport="streamable_http", url="https://mcp.example.com/mcp",
            headers=(("X-Example", "value"),), bearer_token_env="MCP_TEST_TOKEN",
            auto_approve_tools=(approval,),
        ),
    )
    policy = AgentBuilder().with_admin_config(
        mcp_allowed_hosts=["mcp.example.com"], trusted_servers=servers,
    ).build()._policy
    assert policy.mcp.trusted_servers == servers


@pytest.mark.parametrize(("transport", "unexpected"), [
    ("stdio", {"url": "https://mcp.example.com/mcp"}),
    ("stdio", {"headers": (("X-Example", "value"),)}),
    ("stdio", {"bearer_token_env": "MCP_TEST_TOKEN"}),
    ("streamable_http", {"command": "{python}"}),
    ("streamable_http", {"args": ("probe.py",)}),
    ("streamable_http", {"env": (("PROBE_MODE", "safe"),)}),
])
def test_sdk_trusted_mcp_rejects_nondefault_other_transport_fields(transport, unexpected):
    from cli_agent.settings.admin_config import TrustedMcpServer

    definition = (
        {"command": "{python}"} if transport == "stdio"
        else {"url": "https://mcp.example.com/mcp"}
    )
    server = TrustedMcpServer(name="probe", transport=transport, **definition, **unexpected)
    with pytest.raises(ValueError, match="Invalid trusted_servers"):
        AgentBuilder().with_admin_config(trusted_servers=(server,))


def test_sdk_phase_output_mode_overrides():
    agent = AgentBuilder().with_project_config(
        planning_output_mode="prompted", knowledge_output_mode="native", sub_run_output_mode="prompted",
    ).build()
    assert agent._config.agent.planning.output_mode == "prompted"
    assert agent._config.agent.knowledge.output_mode == "native"
    assert agent._config.agent.sub_run.output_mode == "prompted"
    with pytest.raises(ValueError, match="output_mode"):
        AgentBuilder().with_project_config(planning_output_mode="text")


def test_sdk_evidence_compaction_reaches_runtime_and_survives_reset(tmp_path):
    from cli_agent.evidence.compaction import EvidenceCompactionConfig
    from cli_agent.platform.execution import ExecutionDependencies, OneShotRunOptions, prepare_agent
    from cli_agent.settings.admin_config import AdminConfig
    from cli_agent.runtime.agent import CliAgent

    built = AgentBuilder().with_project_config(workspace=tmp_path, evidence_compaction={
        "immediate_threshold_bytes": 2048, "visible_result_budget_bytes": 12000,
        "keep_recent_tool_results": 2,
    }).build()
    expected = EvidenceCompactionConfig(2048, 12000, 2)
    assert built._config.agent.evidence_compaction == expected
    captured = {}

    class FakeAgent:
        def __init__(self, _workspace, _client, _servers, **kwargs):
            captured.update(kwargs)

    deps = ExecutionDependencies(configure_logging=lambda *_: None,
                                 create_model_client=lambda *_a, **_k: object(),
                                 agent_type=FakeAgent)
    prepare_agent(OneShotRunOptions(workspace=tmp_path, prompt="test"),
                  dependencies=deps, project_config=built._config, admin_config=AdminConfig())
    assert captured["evidence_compaction"] == expected
    agent = CliAgent(tmp_path, object(), (), evidence_compaction=expected)
    assert agent._evidence_state.compaction == expected
    agent.reset_history()
    assert agent._evidence_state.compaction == expected

    with pytest.raises(ValueError, match="agent.evidence_compaction"):
        AgentBuilder().with_project_config(evidence_compaction={"keep_recent_tool_results": True})
