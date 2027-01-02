"""Administrative diagnostics permission and private trace regressions."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent.platform.execution import ExecutionDependencies, OneShotRunOptions, run_once
from cli_agent.runtime.agent import CliAgent
from cli_agent.runtime.debug_trace import DebugTrace, trace_mcp_result, traced_chat
from cli_agent.settings.admin_config import AdminConfig, load_admin_config
from cli_agent.settings.config import AppConfig, LoggingConfig, load_config
from cli_agent.settings.debug_policy import effective_debug_config


class RecordingModel:
    model = "test"

    async def chat(self, messages, tools, **kwargs):
        return {"role": "assistant", "content": "sensitive-answer"}


def records(workspace: Path):
    paths = list((workspace / ".cli-agent" / "traces").glob("*.jsonl"))
    assert len(paths) == 1
    return [json.loads(line) for line in paths[0].read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("grant", [False, True])
@pytest.mark.parametrize("enable", [False, True])
def test_effective_policy_requires_both_flags(grant, enable):
    config = AppConfig(logging=LoggingConfig(debug_trace=enable))
    result = effective_debug_config(config, AdminConfig(allow_debug_trace=grant))
    assert result.logging.debug_trace is (grant and enable)


def test_admin_policy_parses_strictly(tmp_path):
    path = tmp_path / "admin.toml"
    assert not load_admin_config(path).allow_debug_trace
    path.write_text("[logging]\nallow_debug_trace = true\n", encoding="utf-8")
    assert load_admin_config(path).allow_debug_trace
    for value in ('"true"', '1'):
        path.write_text(f"[logging]\nallow_debug_trace = {value}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="allow_debug_trace"):
            load_admin_config(path)


def test_project_override_can_enable_and_disable_trace_but_not_grant(tmp_path):
    global_file = tmp_path / "config.toml"
    global_file.write_text("[logging]\ndebug_trace = false\n", encoding="utf-8")
    private = tmp_path / ".cli-agent"
    private.mkdir()
    project = private / "project.toml"
    project.write_text("[logging]\ndebug_trace = true\nallow_debug_trace = true\n", encoding="utf-8")
    config = load_config(global_file, workspace=tmp_path)
    assert config.logging.debug_trace
    assert not effective_debug_config(config, AdminConfig()).logging.debug_trace
    assert effective_debug_config(config, AdminConfig(allow_debug_trace=True)).logging.debug_trace
    global_file.write_text("[logging]\ndebug_trace = true\n", encoding="utf-8")
    project.write_text("[logging]\ndebug_trace = false\n", encoding="utf-8")
    config = load_config(global_file, workspace=tmp_path)
    assert not config.logging.debug_trace
    assert effective_debug_config(config, AdminConfig(allow_debug_trace=True), requested=True).logging.debug_trace


def test_removed_content_logging_cannot_silently_enable_full_trace(tmp_path):
    path = tmp_path / "config.toml"
    for flag in ("log_prompts", "log_tool_calls", "log_model_messages", "log_tool_results"):
        path.write_text(f"[logging]\n{flag} = true", encoding="utf-8")
        with pytest.raises(ValueError, match="was removed"):
            load_config(path)
        path.write_text(f"[logging]\n{flag} = false", encoding="utf-8")
        assert not load_config(path).logging.debug_trace


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", [False, True])
async def test_managed_execution_honors_project_trace_only(tmp_path, grant):
    config_file = tmp_path / "config.toml"
    config_file.write_text("[logging]\ndebug_trace = false\n", encoding="utf-8")
    project_dir = tmp_path / ".cli-agent"
    project_dir.mkdir()
    (project_dir / "project.toml").write_text(
        "[logging]\ndebug_trace = true\n", encoding="utf-8",
    )
    deps = ExecutionDependencies(
        load_config=load_config,
        load_admin_config=lambda: AdminConfig(allow_debug_trace=grant),
        configure_logging=lambda _config: None,
        create_model_client=lambda *_args, **_kw: RecordingModel(),
    )
    result = await run_once(OneShotRunOptions(workspace=tmp_path, config_file=config_file,
                                              prompt="sensitive-prompt"), dependencies=deps)
    assert result.answer == "sensitive-answer"
    assert not list(project_dir.glob("*.json"))
    if grant:
        trace = records(tmp_path)
        assert any(row["event"] == "user.message" and row["data"]["message"]["content"] == "sensitive-prompt" for row in trace)
        assert any(row["event"] == "llm.request" for row in trace)
        assert any(row["event"] == "llm.response" and row["data"]["message"]["content"] == "sensitive-answer" for row in trace)
        assert trace[-1]["event"] == "session.closed"
    else:
        assert not (project_dir / "traces").exists()


@pytest.mark.asyncio
async def test_trace_records_history_approvals_and_raw_tool_response(tmp_path):
    async def approve(_name, _arguments):
        return "session"

    agent = CliAgent(tmp_path, RecordingModel(), (),
                     logging_config=LoggingConfig(enabled=False, debug_trace=True),
                     approval_callback=approve)
    async with agent:
        await agent.ask("first-private")
        await agent.ask("second-private")
        assert await agent._approve_tool_call("external__write", {"text": "approval-private"})
        trace_mcp_result(agent, SimpleNamespace(
            structuredContent={"result": "raw-private"}, content=[], isError=False,
        ), phase="main", tool="external__write", call_id="example")
        await traced_chat(agent, "vision-test", messages=[{
            "role": "user", "content": "image", "images": [
                {"mime_type": "image/png", "data": "binary-private"}],
        }], tools=[])
        agent.reset_history()
    trace = records(tmp_path)
    assert [row["sequence"] for row in trace] == list(range(1, len(trace) + 1))
    second = [record["data"] for record in trace if record["event"] == "user.message"][1]
    assert second["history"][0]["content"] == "first-private"
    assert any(row["event"] == "approval.requested" and row["data"]["arguments"]["text"] == "approval-private" for row in trace)
    assert any(row["event"] == "approval.decided" and row["data"]["status"] == "session" for row in trace)
    assert any(row["event"] == "tool.raw_result" and row["data"]["result"]["structuredContent"]["result"] == "raw-private" for row in trace)
    assert any(row["event"] == "history.reset" for row in trace)
    assert "binary-private" not in json.dumps(trace)
    path = next((tmp_path / ".cli-agent" / "traces").glob("*.jsonl"))
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    assert (path.parent / ".gitignore").read_text().splitlines()[-1] == "*"


@pytest.mark.parametrize("target", [".cli-agent", ".cli-agent/traces", ".cli-agent/traces/.gitignore"])
def test_trace_refuses_symlinks(tmp_path, target):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = workspace / target
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink not available")
    writer = DebugTrace(workspace)
    writer.emit("user.message", message="must-not-leak")
    assert writer.stopped
    assert list(outside.iterdir()) == []


def test_trace_size_limit_is_explicit_and_never_exceeded(tmp_path, monkeypatch):
    from cli_agent.runtime import debug_trace
    monkeypatch.setattr(debug_trace, "MAX_TRACE_BYTES", 800)
    writer = DebugTrace(tmp_path)
    writer.emit("session.started")
    writer.emit("too_big", message="a" * 1000)
    writer.emit("ignored")
    trace = records(tmp_path)
    assert trace[-1]["event"] == "trace.limit_reached"
    assert writer.stopped
    assert writer.path.stat().st_size <= 800


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", [False, True])
async def test_cli_trace_request_alone_cannot_bypass_admin(tmp_path, grant):
    deps = ExecutionDependencies(
        load_config=lambda _: AppConfig(),
        load_admin_config=lambda: AdminConfig(allow_debug_trace=grant),
        configure_logging=lambda _: None,
        create_model_client=lambda *_args, **_kw: RecordingModel(),
    )
    result = await run_once(OneShotRunOptions(workspace=tmp_path, prompt="private", debug_trace=True),
                            dependencies=deps)
    assert result.answer == "sensitive-answer"
    assert (tmp_path / ".cli-agent" / "traces").exists() is grant
    assert not (tmp_path / ".cli-agent" / "history.json").exists()


@pytest.mark.asyncio
async def test_application_log_never_receives_trace_contents(tmp_path, caplog):
    import logging

    application_logger = logging.getLogger("cli_agent")
    application_logger.addHandler(caplog.handler)
    original_level = application_logger.level
    application_logger.setLevel(logging.DEBUG)
    try:
        agent = CliAgent(tmp_path, RecordingModel(), (), logging_config=LoggingConfig(debug_trace=True))
        async with agent:
            await agent.ask("private-user-marker")
            agent._append_tool_error([], {"id": "test"}, "tool", "private-schema-error")
        assert "private-user-marker" not in caplog.text
        assert "sensitive-answer" not in caplog.text
        assert "private-schema-error" not in caplog.text
        assert any(row["event"] == "tool.rejected" for row in records(tmp_path))
    finally:
        application_logger.setLevel(original_level)
        application_logger.removeHandler(caplog.handler)

def test_removed_context_dump_flag_does_not_silently_enable_trace(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("dump_llm_context = true", encoding="utf-8")
    with pytest.raises(ValueError, match="dump_llm_context was removed"):
        load_config(path)
    path.write_text("dump_llm_context = false", encoding="utf-8")
    assert not load_config(path).logging.debug_trace


@pytest.mark.asyncio
async def test_trace_and_reset_never_touch_legacy_dump_files(tmp_path):
    parent = tmp_path / ".cli-agent"
    parent.mkdir()
    history = parent / "history.json"
    history.write_text("old legacy file", encoding="utf-8")
    agent = CliAgent(tmp_path, RecordingModel(), (), trace_step="example.foreach-1",
                     logging_config=LoggingConfig(debug_trace=True))
    async with agent:
        await agent.ask("private")
        agent.reset_history()
    assert history.read_text(encoding="utf-8") == "old legacy file"
    assert list(parent.glob("*.json")) == [history]
    trace = records(tmp_path)
    assert any(row["event"] == "session.started" and row["data"]["flow_step"] == "example.foreach-1" for row in trace)
    assert any(row["event"] == "history.reset" for row in trace)
