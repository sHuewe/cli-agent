"""Named debug bundles reuse effective configuration and live diagnostic snapshots."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent.context.web_context_agent import LoopTokenUsage, WebContextCliAgent
from cli_agent.interfaces import cli
from cli_agent.models.model import TokenUsage
from cli_agent.platform.debug_export import DebugExport, validate_debug_name
from cli_agent.platform.execution import ExecutionDependencies, OneShotRunOptions, run_once
from cli_agent.platform.logging_setup import process_log_file
from cli_agent.platform.os_operations import Workspace, WorkspaceError
from cli_agent.settings.admin_config import AdminConfig
from cli_agent.settings.config import AppConfig, LoggingConfig, McpServerConfig, ModelConfig


def _policy(**kwargs):
    return AdminConfig(allow_debug_trace=True, minimum_output_ai_label="none", **kwargs)


def _read(directory: Path, name: str):
    return json.loads((directory / name).read_text(encoding="utf-8"))


class _Agent:
    def __init__(self, _workspace, _client, _servers, **kwargs):
        self.logging = kwargs["logging_config"]
        self.active = False
        self.prompts = []

    async def __aenter__(self):
        self.active = True
        return self

    async def __aexit__(self, *_args):
        self.active = False
        if self.logging.enabled:
            with process_log_file(self.logging.file).open("a", encoding="utf-8") as handle:
                handle.write("closed\n")

    async def ask(self, prompt):
        self.prompts.append(prompt)
        if prompt == "tokens":
            return "usage report"
        return "answer"

    def working_messages_snapshot(self):
        assert self.active  # snapshot must precede cleanup
        return [{"role": "assistant", "content": "answer"}]

    def working_tools_snapshot(self):
        return [{"function": {"name": "lookup"}}]

    def working_tool_discovery_snapshot(self):
        return {"direct": ["lookup"], "activated": [], "deferred": []}

    def sub_run_snapshots(self):
        return [
            {"id": "sub-1", "messages": [{"role": "user", "content": "task 1"}]},
            {"id": "sub-2", "messages": [{"role": "user", "content": "task 2"}]},
        ]

    def planning_run_snapshot(self):
        return {"messages": [{"role": "user", "content": "plan"}]}

    def knowledge_run_snapshots(self):
        return [{"messages": [{"role": "user", "content": "knowledge"}]}]

    def evidence_validation_run_snapshots(self):
        return [{"messages": [{"role": "user", "content": "verify"}]}]

    def cleanup_run_snapshots(self):
        return [{"messages": [{"role": "user", "content": "cleanup"}]}]

    def token_usage_snapshot(self):
        assert self.active
        return {"text": "usage report", "phases": {"main": {"total_tokens": 42}}, "sub_runs": []}


def _dependencies(config: AppConfig, *, policy=None, agent_type=_Agent):
    def setup_logs(logging_config):
        if not logging_config.enabled:
            return
        current = process_log_file(logging_config.file)
        current.parent.mkdir(parents=True, exist_ok=True)
        current.write_text("start\n", encoding="utf-8")
        current.with_name(current.name + ".1").write_text("rotated\n", encoding="utf-8")
        current.with_name(current.name + ".lock").write_text("lock", encoding="utf-8")
        process_log_file(logging_config.file, pid=os.getpid() + 1).write_text("other", encoding="utf-8")

    return ExecutionDependencies(
        load_config=lambda *_args, **_kwargs: config,
        load_admin_config=lambda: policy if policy is not None else _policy(),
        configure_logging=setup_logs,
        create_model_client=lambda *_args, **_kwargs: SimpleNamespace(model="test"),
        agent_type=agent_type,
    )


def test_named_export_one_shot_effective_config_and_all_phases(tmp_path, monkeypatch):
    # Exercise actual user/project merging rather than constructing the merged
    # AppConfig by hand. Keep application logs outside the workspace.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".cli-agent").mkdir()
    (workspace / ".cli-agent" / "project.toml").write_text(
        '[model]\nmodel = "project-model"\n[agent.main]\ntool_deferring = true\n',
        encoding="utf-8",
    )
    user = tmp_path / "user.toml"
    user.write_text(
        '[model]\nmodel = "user-model"\napi_key_env = "TEST_KEY"\n'
        '[model.headers]\nX-Key = "literal-secret"\n'
        '[agent]\nevidence_validation_enabled = true\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_KEY", "environment-secret")
    result = asyncio.run(run_once(
        OneShotRunOptions(workspace=workspace, prompt="q", config_file=user,
                          model="cli-model", debug_name="exp_a", output=Path("out.md")),
        dependencies=_dependencies(AppConfig()),
    ))
    directory = workspace / ".cli-agent" / "debug" / "exp_a"
    effective = _read(directory, "config.json")
    assert result.config.model.model == effective["model"]["model"] == "cli-model"
    assert effective["model"]["api_key_env"] == "TEST_KEY"
    assert effective["model"]["headers"] == {"X-Key": "[redacted]"}
    assert "literal-secret" not in (directory / "config.json").read_text(encoding="utf-8")
    assert "environment-secret" not in (directory / "config.json").read_text(encoding="utf-8")
    assert effective["agent"]["main"]["tool_deferring"] is True
    assert effective["agent"]["evidence_validation_enabled"] is True

    context = _read(directory, "llm_context.json")
    assert context["messages"][0]["content"] == "answer"
    assert context["working_tools"][0]["function"]["name"] == "lookup"
    assert context["working_tool_discovery"]["direct"] == ["lookup"]
    assert [run["id"] for run in context["sub_runs"]] == ["sub-1", "sub-2"]
    for phase in ("planning_run", "knowledge_runs", "evidence_validation_runs", "cleanup_runs"):
        assert context[phase]
    tokens = _read(directory, "tokens.json")
    assert tokens["text"] == result.usage == "usage report"
    assert tokens["phases"]["main"]["total_tokens"] == 42
    assert (workspace / "out.md").read_bytes() == (directory / "result.md").read_bytes() == b"answer"

    current = process_log_file(result.config.logging.file)
    assert (directory / current.name).read_bytes() == current.read_bytes()
    assert "closed" in (directory / current.name).read_text(encoding="utf-8")
    assert (directory / (current.name + ".1")).read_text(encoding="utf-8") == "rotated\n"
    assert not (directory / (current.name + ".lock")).exists()
    assert not (directory / process_log_file(result.config.logging.file, pid=os.getpid() + 1).name).exists()
    assert (directory.parent / ".gitignore").read_text(encoding="utf-8") == "*\n"


def test_named_export_failed_run_keeps_context_and_logs(tmp_path):
    class FailingAgent(_Agent):
        async def ask(self, prompt):
            raise RuntimeError("model failed")

    config = AppConfig(logging=LoggingConfig(file=tmp_path / "logs" / "cli-agent.log"))
    workspace = tmp_path / "work"
    workspace.mkdir()
    with pytest.raises(RuntimeError, match="model failed"):
        asyncio.run(run_once(
            OneShotRunOptions(workspace=workspace, prompt="q", debug_name="failed"),
            dependencies=_dependencies(config, agent_type=FailingAgent),
        ))
    directory = workspace / ".cli-agent" / "debug" / "failed"
    assert (directory / "config.json").is_file()
    assert (directory / "llm_context.json").is_file()
    assert (directory / "tokens.json").is_file()
    assert "closed" in (directory / process_log_file(config.logging.file).name).read_text(encoding="utf-8")
    assert not (directory / "result.md").exists()


def test_debug_export_denied_without_grant_and_no_overwrite(tmp_path):
    with pytest.raises(PermissionError, match="allow_debug_trace"):
        DebugExport(tmp_path, "denied", AppConfig(), AdminConfig())
    assert not (tmp_path / ".cli-agent").exists()
    export = DebugExport(tmp_path, "exp", AppConfig(), _policy())
    previous = (export.directory / "config.json").read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        DebugExport(tmp_path, "exp", AppConfig(), _policy())
    assert (export.directory / "config.json").read_bytes() == previous


@pytest.mark.parametrize("name", ["", ".", "..", "../x", "a/b", r"a\b", "C:x", "CON", "nul.txt", "a.", "a "])
def test_debug_name_rejects_unsafe_names(name):
    with pytest.raises(ValueError):
        validate_debug_name(name)


def test_debug_export_rejects_symlinked_directory(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "work"
    workspace.mkdir()
    parent = workspace / ".cli-agent"
    parent.mkdir()
    try:
        (parent / "debug").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks not available")
    with pytest.raises(ValueError, match="Unsafe debug export"):
        DebugExport(workspace, "exp", AppConfig(), _policy())
    assert not list(outside.iterdir())


def test_debug_export_respects_output_label_and_logging_disabled(tmp_path):
    config = AppConfig(model=ModelConfig(model="chosen-model"),
                       logging=LoggingConfig(enabled=False))
    export = DebugExport(tmp_path, "labeled", config,
                         AdminConfig(allow_debug_trace=True, minimum_output_ai_label="inline"))
    export.write_result("answer")
    export.copy_logs()
    result = (export.directory / "result.md").read_bytes()
    meta = _read(export.directory, "result.md.ai-meta.json")
    assert b"AI-generated content" in result and b"chosen-model" in result
    assert hashlib.sha256(result).hexdigest() == meta["content_sha256"]
    assert not list(export.directory.glob("*.log*"))


def test_debug_directory_denied_even_by_specific_workspace_grant(tmp_path):
    from cli_agent.platform.workspace_core import AllowedPath
    export = DebugExport(tmp_path, "private", AppConfig(), _policy())
    workspace = Workspace.from_directory(
        tmp_path, McpServerConfig(name="os", config={"allow_write_files": True}),
        allowed_paths=(AllowedPath(export.directory, "write"),),
    )
    with pytest.raises(WorkspaceError):
        workspace.resolve_metadata_path(".cli-agent/debug/private/config.json")
    with pytest.raises(WorkspaceError):
        workspace.check_directory_write(".cli-agent/debug/private")


def test_token_usage_snapshot_keeps_original_text_and_per_run_metrics():
    agent = object.__new__(WebContextCliAgent)
    main = LoopTokenUsage.from_requests([TokenUsage(13, 5, 18), None])
    child = LoopTokenUsage.from_requests([TokenUsage(4, 2, 6)])
    agent._last_phase_usage = {"main": main, "sub": child}
    agent._last_sub_run_usage = {"sub-1": child}
    agent._sub_runs = [{"id": "sub-1"}, {"id": "sub-2"}]
    tokens = agent.token_usage_snapshot()
    assert tokens["text"] == agent.token_usage_text()
    assert tokens["phases"]["main"]["requests"] == 2
    assert tokens["phases"]["main"]["usage_requests"] == 1
    assert tokens["phases"]["main"]["total_tokens"] == 18
    assert tokens["sub_runs"][0]["usage"]["total_tokens"] == 6
    assert tokens["sub_runs"][1]["usage"] is None


def test_terminal_cli_passes_debug_name_to_one_shot(tmp_path, monkeypatch):
    captured = []
    async def fake_run_once(options, **_kwargs):
        captured.append(options)
        return SimpleNamespace(answer="answer", usage="usage", web_context_statuses=())

    monkeypatch.setattr(cli, "load_config", lambda *_args, **_kwargs: AppConfig())
    monkeypatch.setattr(cli, "load_admin_config", _policy)
    monkeypatch.setattr(cli, "run_once", fake_run_once)
    args = cli.build_parser().parse_args(["--workspace", str(tmp_path), "--debug-name", "exp", "q"])
    asyncio.run(cli.run(args))
    assert captured[0].debug_name == "exp"
    assert cli.build_parser().parse_args(["q"]).debug_name is None


def test_web_ui_rejects_named_export():
    args = cli.build_parser().parse_args(["--with-web-ui", "--debug-name", "exp"])
    with pytest.raises(ValueError, match="not --with-web-ui"):
        asyncio.run(cli.run(args))

def test_interactive_terminal_exports_latest_answer(tmp_path, monkeypatch):
    cfg = AppConfig(logging=LoggingConfig(enabled=False))
    monkeypatch.setattr(cli, "load_config", lambda *_args, **_kwargs: cfg)
    monkeypatch.setattr(cli, "load_admin_config", _policy)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "create_model_client", lambda *_args, **_kwargs: SimpleNamespace(model="test"))
    monkeypatch.setattr(cli, "WebContextCliAgent", _Agent)
    prompts = iter(["q", "tokens", "quit"])
    monkeypatch.setattr("builtins.input", lambda *_args: next(prompts))
    args = cli.build_parser().parse_args(["--workspace", str(tmp_path), "--debug-name", "interactive"])
    asyncio.run(cli.run(args))
    directory = tmp_path / ".cli-agent" / "debug" / "interactive"
    assert (directory / "result.md").read_text(encoding="utf-8") == "answer"
    assert _read(directory, "tokens.json")["text"] == "usage report"
    assert _read(directory, "llm_context.json")["messages"][0]["content"] == "answer"
