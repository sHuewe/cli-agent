from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent.settings.admin_config import AdminConfig
from cli_agent.settings.config import AppConfig, ModelConfig
from cli_agent.platform.execution import (
    ConversationRunOptions,
    ExecutionDependencies,
    OneShotRunOptions,
    apply_data_override,
    apply_workspace_access_override,
    build_preapproval_callback,
    run_conversation,
    run_once,
)
from cli_agent.context.file_context import FileContext
from cli_agent.models.model import (
    ModelRequestError,
    ModelRetryPolicy,
    RetryingModelClient,
)


def _config() -> AppConfig:
    return AppConfig(
        model=ModelConfig(
            provider="openai",
            model="test-model",
            base_url="http://localhost:11434/v1",
        )
    )


def test_workspace_access_read_and_write_are_explicit() -> None:
    read = apply_workspace_access_override(
        _config(),
        workspace_access="read",
    )
    write = apply_workspace_access_override(
        _config(),
        workspace_access="write",
    )

    assert read.mcp_servers[0].name == "os"
    assert read.mcp_servers[0].allow_write_files() is False
    assert write.mcp_servers[0].name == "os"
    assert write.mcp_servers[0].allow_write_files() is True


def test_workspace_access_none_removes_os_server() -> None:
    writable = apply_workspace_access_override(
        _config(),
        workspace_access="write",
    )

    disabled = apply_workspace_access_override(
        writable,
        workspace_access="none",
    )

    assert disabled.mcp_servers == ()


def test_run_once_uses_core_modules_without_cli_process(
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}

    class FakeAgent:
        instances = 0

        def __init__(self, workspace, model_client, servers, **kwargs):
            type(self).instances += 1
            captured["workspace"] = workspace
            captured["servers"] = servers
            captured["kwargs"] = kwargs
            captured["prompts"] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def ask(self, prompt):
            captured["prompts"].append(prompt)
            if prompt == "tokens":
                return "usage"
            return "answer"

    dependencies = ExecutionDependencies(
        load_config=lambda _path: _config(),
        load_admin_config=lambda: AdminConfig(),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: SimpleNamespace(
            model="test-model",
            base_url="http://localhost:11434/v1",
        ),
        agent_type=FakeAgent,
    )

    result = asyncio.run(
        run_once(
            OneShotRunOptions(
                workspace=tmp_path,
                prompt="do work",
                workspace_access="read",
            ),
            dependencies=dependencies,
        )
    )

    assert result.answer == "answer"
    assert result.usage == "usage"
    assert captured["workspace"] == tmp_path.resolve()
    assert captured["servers"][0].allow_write_files() is False
    assert captured["prompts"] == ["do work", "tokens"]
    assert FakeAgent.instances == 1



def test_run_once_rejects_missing_workspace(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Arbeitsordner existiert nicht"):
        asyncio.run(
            run_once(
                OneShotRunOptions(
                    workspace=tmp_path / "missing",
                    prompt="work",
                )
            )
        )


def test_run_once_rejects_blank_prompt_before_loading_dependencies(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="darf nicht leer sein"):
        asyncio.run(
            run_once(
                OneShotRunOptions(
                    workspace=tmp_path,
                    prompt="   ",
                )
            )
        )


def test_run_once_rejects_mixed_prepared_and_raw_file_options(
    tmp_path: Path,
) -> None:
    context_path = tmp_path / "context.txt"
    context_path.write_text("context", encoding="utf-8")
    prepared = FileContext(
        "context.txt",
        "context",
        context_path,
        len(b"context"),
    )
    dependencies = ExecutionDependencies(
        load_config=lambda _path: _config(),
        load_admin_config=lambda: AdminConfig(),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=object,
    )

    with pytest.raises(ValueError, match="Prepared file options must not be provided together with context_files/outp"):
        asyncio.run(
            run_once(
                OneShotRunOptions(
                    workspace=tmp_path,
                    prompt="work",
                    context_files=(Path("context.txt"),),
                    prepared_file_contexts=(prepared,),
                ),
                dependencies=dependencies,
            )
        )


def test_workspace_access_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError, match="workspace_access"):
        apply_workspace_access_override(
            _config(),
            workspace_access="admin",
        )

def test_each_run_once_creates_fresh_agent_instance(
    tmp_path: Path,
) -> None:
    instances = []

    class FakeAgent:
        def __init__(self, *_args, **_kwargs):
            instances.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def ask(self, prompt):
            return "usage" if prompt == "tokens" else "answer"

    dependencies = ExecutionDependencies(
        load_config=lambda _path: _config(),
        load_admin_config=lambda: AdminConfig(),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=FakeAgent,
    )

    async def execute() -> None:
        await run_once(
            OneShotRunOptions(
                workspace=tmp_path,
                prompt="one",
            ),
            dependencies=dependencies,
        )
        await run_once(
            OneShotRunOptions(
                workspace=tmp_path,
                prompt="two",
            ),
            dependencies=dependencies,
        )

    asyncio.run(execute())

    assert len(instances) == 2
    assert instances[0] is not instances[1]


def test_build_preapproval_callback_matches_exact_tool_name() -> None:
    fallback_calls = []

    async def fallback(tool_name, arguments):
        fallback_calls.append((tool_name, arguments))
        return False

    callback = build_preapproval_callback(
        ["write_file"],
        fallback=fallback,
    )

    assert asyncio.run(callback("write_file", {"path": "a.txt"})) is True
    assert asyncio.run(callback("write_file_extra", {})) is False
    assert fallback_calls == [("write_file_extra", {})]



def test_retrying_model_client_retries_only_retryable_errors(
    monkeypatch,
) -> None:
    class FakeModel:
        model = "m"
        base_url = "http://localhost"
        last_usage = None
        usage_history = []

        def __init__(self):
            self.calls = 0

        async def chat(self, messages, tools):
            self.calls += 1
            if self.calls < 3:
                raise ModelRequestError("temporary", retryable=True)
            return {"content": "ok"}

    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("cli_agent.models.model.asyncio.sleep", fake_sleep)

    model = FakeModel()
    retrying = RetryingModelClient(
        model,
        ModelRetryPolicy(
            max_attempts=3,
            initial_delay_seconds=1,
            backoff_multiplier=2,
            max_delay_seconds=10,
        ),
    )

    result = asyncio.run(retrying.chat([], []))

    assert result == {"content": "ok"}
    assert model.calls == 3
    assert sleeps == [1, 2]


def test_retrying_model_client_does_not_retry_permanent_error(
    monkeypatch,
) -> None:
    class FakeModel:
        model = "m"
        base_url = "http://localhost"
        last_usage = None
        usage_history = []

        def __init__(self):
            self.calls = 0

        async def chat(self, messages, tools):
            self.calls += 1
            raise ModelRequestError("permanent", retryable=False)

    async def fail_sleep(_delay):
        raise AssertionError("sleep must not be called")

    monkeypatch.setattr("cli_agent.models.model.asyncio.sleep", fail_sleep)

    model = FakeModel()
    retrying = RetryingModelClient(
        model,
        ModelRetryPolicy(max_attempts=5),
    )

    try:
        asyncio.run(retrying.chat([], []))
    except ModelRequestError as exc:
        assert exc.retryable is False
    else:
        raise AssertionError("expected ModelRequestError")

    assert model.calls == 1


def test_run_once_wraps_model_with_retry_policy(
    tmp_path: Path,
) -> None:
    captured = {}

    class BaseModel:
        model = "configured-model"
        base_url = "http://localhost"
        last_usage = None
        usage_history = []

        async def chat(self, *_args, **_kwargs):
            return {"content": "unused"}

    class FakeAgent:
        def __init__(self, _workspace, model_client, _servers, **_kwargs):
            captured["model_client"] = model_client

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def ask(self, prompt):
            return "usage" if prompt == "tokens" else "answer"

    dependencies = ExecutionDependencies(
        load_config=lambda _path: _config(),
        load_admin_config=lambda: AdminConfig(),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: BaseModel(),
        agent_type=FakeAgent,
    )

    policy = ModelRetryPolicy(max_attempts=3)
    asyncio.run(
        run_once(
            OneShotRunOptions(
                workspace=tmp_path,
                prompt="work",
                retry_policy=policy,
            ),
            dependencies=dependencies,
        )
    )

    assert isinstance(captured["model_client"], RetryingModelClient)


def test_explicit_retry_policy_replaces_configured_policy_without_nesting():
    class FailingModel:
        model = "m"
        base_url = "http://localhost"
        usage_history = []

        def __init__(self):
            self.calls = 0

        async def request_native(self, *_args):
            self.calls += 1
            raise ModelRequestError("HTTP 500", retryable=True)

    raw = FailingModel()
    configured = RetryingModelClient(raw, ModelRetryPolicy(max_attempts=5))
    override = RetryingModelClient(configured, ModelRetryPolicy(max_attempts=1))
    with pytest.raises(ModelRequestError, match="HTTP 500"):
        asyncio.run(override.request_native([], None, None))
    assert raw.calls == 1
    assert override._client is raw

    history = []
    override.usage_history = history
    assert raw.usage_history is history


def test_retrying_model_client_caps_initial_delay_at_maximum(
    monkeypatch,
) -> None:
    class FakeModel:
        model = "m"
        base_url = "http://localhost"
        last_usage = None
        usage_history = []

        def __init__(self):
            self.calls = 0

        async def chat(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                raise ModelRequestError("temporary", retryable=True)
            return {"content": "ok"}

    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("cli_agent.models.model.asyncio.sleep", fake_sleep)

    retrying = RetryingModelClient(
        FakeModel(),
        ModelRetryPolicy(
            max_attempts=2,
            initial_delay_seconds=60,
            max_delay_seconds=0,
        ),
    )

    result = asyncio.run(retrying.chat([], []))

    assert result == {"content": "ok"}
    assert sleeps == []


def test_workspace_write_passes_mutation_protected_paths_to_os_server(
    tmp_path: Path,
) -> None:
    prompt = (tmp_path / "prompt.md").resolve()
    context = (tmp_path / "context.txt").resolve()

    config = apply_workspace_access_override(
        _config(),
        workspace_access="write",
        mutation_protected_paths=(prompt, context),
    )

    server = config.mcp_servers[0]
    assert server.name == "os"
    assert server.allow_write_files() is True
    assert server.args[-2:] == ("--access", "write")
    assert server.literal_args == (
        "--mutation-protected-path",
        str(prompt),
        "--mutation-protected-path",
        str(context),
    )


def test_run_once_defaults_to_text_response_format(tmp_path: Path) -> None:
    captured = {}

    class FakeAgent:
        def __init__(self, *_args, **kwargs):
            captured["response_format"] = kwargs["response_format"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def ask(self, prompt):
            return "usage" if prompt == "tokens" else "plain text"

    dependencies = ExecutionDependencies(
        load_config=lambda _path: _config(),
        load_admin_config=lambda: AdminConfig(),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=FakeAgent,
    )

    result = asyncio.run(
        run_once(
            OneShotRunOptions(
                workspace=tmp_path,
                prompt="work",
            ),
            dependencies=dependencies,
        )
    )

    assert result.answer == "plain text"
    assert captured["response_format"] == "text"


def test_run_once_rejects_unknown_response_format(tmp_path: Path) -> None:
    dependencies = ExecutionDependencies(
        load_config=lambda _path: _config(),
        load_admin_config=lambda: AdminConfig(),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=object,
    )

    with pytest.raises(ValueError, match="response_format"):
        asyncio.run(
            run_once(
                OneShotRunOptions(
                    workspace=tmp_path,
                    prompt="work",
                    response_format="yaml",
                ),
                dependencies=dependencies,
            )
        )


def test_resolve_excluded_paths_is_workspace_relative_and_deduplicated(
    tmp_path: Path,
) -> None:
    from cli_agent.platform.execution import resolve_excluded_paths

    resolved = resolve_excluded_paths(
        tmp_path,
        (Path("flow"), Path("flow"), Path("docs/manual.txt")),
    )

    assert resolved == (
        (tmp_path / "flow").resolve(),
        (tmp_path / "docs" / "manual.txt").resolve(),
    )


@pytest.mark.parametrize(
    "path",
    [Path("../outside"), Path(r"C:\outside")],
)
def test_resolve_excluded_paths_rejects_workspace_escape(
    tmp_path: Path,
    path: Path,
) -> None:
    from cli_agent.platform.execution import resolve_excluded_paths

    with pytest.raises(ValueError, match="Excluded path"):
        resolve_excluded_paths(tmp_path, (path,))


def test_workspace_access_passes_excluded_paths_as_protected_literal_args(
    tmp_path: Path,
) -> None:
    excluded = ((tmp_path / "flow").resolve(),)

    config = apply_workspace_access_override(
        _config(),
        workspace_access="write",
        excluded_paths=excluded,
    )

    server = config.mcp_servers[0]
    assert server.literal_args[:2] == (
        "--protected-path",
        str(excluded[0]),
    )


def test_run_once_rejects_excluded_paths_without_os_access(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="excluded_paths"):
        asyncio.run(
            run_once(
                OneShotRunOptions(
                    workspace=tmp_path,
                    prompt="work",
                    excluded_paths=(Path("flow"),),
                )
            )
        )



@pytest.mark.parametrize("configured_knowledge_budget", [5, 3])
@pytest.mark.parametrize("budgets", [{}, {"max_tool_calls": 5, "max_additional_knowledge_calls": 0}])
def test_run_conversation_reuses_one_agent_for_all_prompts(
    tmp_path: Path, budgets, configured_knowledge_budget,
) -> None:
    captured: dict[str, object] = {}

    class FakeAgent:
        instances = 0

        def __init__(self, _workspace, _model_client, _servers, **kwargs):
            type(self).instances += 1
            captured["response_format"] = kwargs["response_format"]
            captured["budgets"] = {key: kwargs[key] for key in ("request_tool_limit", "max_additional_knowledge_calls") if key in kwargs}
            captured["prompts"] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def ask(self, prompt):
            captured["prompts"].append(prompt)
            if prompt == "tokens":
                return "usage"
            return f"answer:{prompt}"

    config = _config()
    if configured_knowledge_budget != 5:
        from dataclasses import replace
        config = replace(config, agent=replace(
            config.agent, max_additional_knowledge_calls=configured_knowledge_budget,
        ))
    dependencies = ExecutionDependencies(
        load_config=lambda _path: config,
        load_admin_config=lambda: AdminConfig(),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=FakeAgent,
    )

    result = asyncio.run(
        run_conversation(
            ConversationRunOptions(
                workspace=tmp_path,
                prompts=("one", "two", "final"),
                response_format="json",
                **budgets,
            ),
            dependencies=dependencies,
        )
    )

    assert FakeAgent.instances == 1
    assert captured["prompts"] == ["one", "two", "final", "tokens"]
    assert captured["response_format"] == "json"
    assert result.answer == "answer:final"
    assert result.usage == "usage"
    assert captured["budgets"] == (
        {"request_tool_limit": 5, "max_additional_knowledge_calls": 0}
        if budgets else {"max_additional_knowledge_calls": configured_knowledge_budget}
    )


def test_run_conversation_rejects_local_agent_commands(
    tmp_path: Path,
) -> None:
    for prompt in (
        "enable sensitive_server",
        "disable os",
        "tokens",
        "add_web_context https://example.com",
        "clear_web_context",
    ):
        with pytest.raises(ValueError, match="Conversation prompts must not contain local agent commands\\."):
            asyncio.run(
                run_conversation(
                    ConversationRunOptions(
                        workspace=tmp_path,
                        prompts=("safe", prompt),
                    )
                )
            )


def test_run_conversation_rejects_empty_or_blank_prompts(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="Conversation requires at least one prompt\\."):
        asyncio.run(
            run_conversation(
                ConversationRunOptions(
                    workspace=tmp_path,
                    prompts=(),
                )
            )
        )

    with pytest.raises(ValueError, match="must not be empty"):
        asyncio.run(
            run_conversation(
                ConversationRunOptions(
                    workspace=tmp_path,
                    prompts=("ok", "   "),
                )
            )
        )




def test_data_server_access_is_derived_from_workspace_access() -> None:
    none = apply_data_override(
        _config(),
        enabled=True,
        workspace_access=None,
    )
    read = apply_data_override(
        _config(),
        enabled=True,
        workspace_access="read",
    )
    write = apply_data_override(
        _config(),
        enabled=True,
        workspace_access="write",
    )

    assert none.mcp_servers[0].name == "data"
    assert none.mcp_servers[0].allow_write_files() is False
    assert none.mcp_servers[0].transport == "stdio"
    assert none.mcp_servers[0].args[-2:] == ("--access", "artifacts")

    assert read.mcp_servers[0].name == "data"
    assert read.mcp_servers[0].allow_write_files() is False
    assert read.mcp_servers[0].args[-2:] == ("--access", "read")

    assert write.mcp_servers[0].name == "data"
    assert write.mcp_servers[0].allow_write_files() is True
    assert write.mcp_servers[0].args[-2:] == ("--access", "write")


def test_data_override_is_noop_when_disabled() -> None:
    config = _config()

    result = apply_data_override(
        config,
        enabled=False,
        workspace_access="write",
    )

    assert result is config


def test_data_write_passes_workspace_protections_to_data_server(
    tmp_path: Path,
) -> None:
    protected = (tmp_path / "private.csv").resolve()
    mutation_protected = (tmp_path / "answer.csv").resolve()

    config = apply_data_override(
        _config(),
        enabled=True,
        workspace_access="write",
        excluded_paths=(protected,),
        mutation_protected_paths=(mutation_protected,),
    )

    server = config.mcp_servers[0]
    assert server.name == "data"
    assert server.allow_write_files() is True
    assert server.literal_args == (
        "--protected-path",
        str(protected),
        "--mutation-protected-path",
        str(mutation_protected),
    )


def test_data_none_preserves_path_exclusions_for_session_artifacts(
    tmp_path: Path,
) -> None:
    protected = (tmp_path / "private.csv").resolve()

    config = apply_data_override(
        _config(),
        enabled=True,
        workspace_access=None,
        excluded_paths=(protected,),
    )

    server = config.mcp_servers[0]
    assert server.transport == "stdio"
    assert server.args[-2:] == ("--access", "artifacts")
    assert server.literal_args == ("--protected-path", str(protected))


def test_run_once_enables_artifact_only_data_server_without_os_access(
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}

    class FakeAgent:
        def __init__(self, _workspace, _model_client, servers, **_kwargs):
            captured["servers"] = servers

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def ask(self, prompt):
            return "usage" if prompt == "tokens" else "answer"

    dependencies = ExecutionDependencies(
        load_config=lambda _path: _config(),
        load_admin_config=lambda: AdminConfig(),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=FakeAgent,
    )

    asyncio.run(
        run_once(
            OneShotRunOptions(
                workspace=tmp_path,
                prompt="analyze",
                with_data=True,
            ),
            dependencies=dependencies,
        )
    )

    servers = captured["servers"]
    assert len(servers) == 1
    assert servers[0].name == "data"
    assert servers[0].transport == "stdio"
    assert servers[0].args[-2:] == ("--access", "artifacts")
    assert servers[0].allow_write_files() is False


def test_run_once_combines_os_read_and_data_read(
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}

    class FakeAgent:
        def __init__(self, _workspace, _model_client, servers, **_kwargs):
            captured["servers"] = servers

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def ask(self, prompt):
            return "usage" if prompt == "tokens" else "answer"

    dependencies = ExecutionDependencies(
        load_config=lambda _path: _config(),
        load_admin_config=lambda: AdminConfig(),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=FakeAgent,
    )

    asyncio.run(
        run_once(
            OneShotRunOptions(
                workspace=tmp_path,
                prompt="analyze",
                workspace_access="read",
                with_data=True,
            ),
            dependencies=dependencies,
        )
    )

    servers = captured["servers"]
    assert [server.name for server in servers] == ["os", "data"]
    assert servers[0].args[-2:] == ("--access", "read")
    assert servers[1].args[-2:] == ("--access", "read")


def test_run_once_propagates_effective_workspace_access_to_agent(
    tmp_path: Path,
) -> None:
    captured = {}

    class FakeAgent:
        def __init__(self, *_args, **kwargs):
            captured["workspace_access"] = kwargs["workspace_access"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def ask(self, prompt):
            return "usage" if prompt == "tokens" else "answer"

    dependencies = ExecutionDependencies(
        load_config=lambda _path: _config(),
        load_admin_config=lambda: AdminConfig(),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=FakeAgent,
    )

    asyncio.run(
        run_once(
            OneShotRunOptions(
                workspace=tmp_path,
                prompt="work",
                workspace_access="read",
            ),
            dependencies=dependencies,
        )
    )

    assert captured["workspace_access"] == "read"


def test_read_only_os_mcp_does_not_expand_mutation_checkpoint_arguments(
    tmp_path: Path,
) -> None:
    checkpoints = tuple(
        tmp_path / f"checkpoint-{index:04d}.json"
        for index in range(600)
    )
    config = apply_workspace_access_override(
        _config(),
        workspace_access="read",
        mutation_protected_paths=checkpoints,
    )
    server = config.mcp_servers[0]
    assert server.name == "os"
    assert server.allow_write_files() is False
    assert "--mutation-protected-path" not in server.literal_args


def test_write_os_mcp_retains_all_checkpoint_guards(
    tmp_path: Path,
) -> None:
    checkpoints = tuple(
        tmp_path / f"checkpoint-{index:04d}.json"
        for index in range(600)
    )
    config = apply_workspace_access_override(
        _config(),
        workspace_access="write",
        mutation_protected_paths=checkpoints,
    )
    server = config.mcp_servers[0]
    assert server.literal_args.count("--mutation-protected-path") == 600


@pytest.mark.parametrize("grant", [False, True])
@pytest.mark.parametrize("requested", [False, True])
def test_prepare_agent_applies_telemetry_policy_before_export(
    tmp_path, monkeypatch, grant, requested,
):
    from dataclasses import replace
    from cli_agent.platform import telemetry
    from cli_agent.platform.execution import prepare_agent
    from cli_agent.settings.config import TelemetryConfig

    config = replace(_config(), telemetry=TelemetryConfig(enabled=requested))
    initialized = []
    monkeypatch.setattr(telemetry, "_tracer_for", initialized.append)

    class FakeAgent:
        def __init__(self, *_args, **_kwargs):
            pass

    deps = ExecutionDependencies(
        load_config=lambda _: config,
        load_admin_config=lambda: AdminConfig(telemetry_enabled=grant),
        configure_logging=lambda _: None,
        create_model_client=lambda *_args, **_kwargs: object(),
        agent_type=FakeAgent,
    )
    prepared = prepare_agent(
        OneShotRunOptions(workspace=tmp_path, prompt="test"), dependencies=deps,
    )
    assert prepared.config.telemetry.enabled is (grant and requested)
    assert prepared.agent.telemetry_config.enabled is (grant and requested)
    assert bool(initialized) is (grant and requested)
    assert config.telemetry.enabled is requested
