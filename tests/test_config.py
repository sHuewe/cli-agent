from __future__ import annotations

import logging
from pathlib import Path

import pytest

import cli_agent.settings.config as config_module
from cli_agent.settings.config import load_config
from cli_agent.platform.logging_setup import (
    _FileLock,
    _LOG_OWNER_MARKER,
    _process_lock_file,
    _cleanup_process_log_files,
    configure_logging,
    process_log_file,
)


def test_agent_timezone_defaults_to_system_and_can_be_configured(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text("", encoding="utf-8")
    assert load_config(config_file).agent.timezone is None

    config_file.write_text('[agent]\ntimezone = "Europe/Berlin"\n', encoding="utf-8")
    assert load_config(config_file).agent.timezone == "Europe/Berlin"


@pytest.mark.parametrize(
    "content",
    [
        'agent = "Europe/Berlin"',
        '[agent]\ntimezone = 2',
        '[agent]\ntimezone = ""',
        '[agent]\ntimezone = " Europe/Berlin"',
        '[agent]\ntimezone = "Not/A_Timezone"',
        '[agent]\nunknown = true',
    ],
)
def test_agent_timezone_rejects_invalid_configuration(tmp_path: Path, content: str) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(config_file)


def test_role_tool_deferring_configuration(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text("", encoding="utf-8")
    config = load_config(config_file).agent
    assert not config.main.tool_deferring and not config.sub_run.tool_deferring
    assert config.main.always_visible_tools == config.sub_run.always_visible_tools == ()

    config_file.write_text(
        '[agent.main]\ntool_deferring = true\nalways_visible_tools = ["agent__start_sub_run"]\n'
        '[agent.sub_run]\ntool_deferring = false\nalways_visible_tools = ["os__read_text_file"]\n',
        encoding="utf-8",
    )
    config = load_config(config_file).agent
    assert config.main.tool_deferring and not config.sub_run.tool_deferring
    assert config.main.always_visible_tools == ("agent__start_sub_run",)
    assert config.sub_run.always_visible_tools == ("os__read_text_file",)


@pytest.mark.parametrize("setting", [
    'tool_deferring = "yes"', 'always_visible_tools = "read"',
    'always_visible_tools = ["read", "read"]', 'always_visible_tools = [""]',
    'always_visible_tools = [1]',
])
def test_role_tool_deferring_rejects_invalid_values(tmp_path, setting):
    config_file = tmp_path / "config.toml"
    config_file.write_text("[agent.sub_run]\n" + setting, encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(config_file)


def test_load_logging_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_dir = tmp_path / "state"
    monkeypatch.setattr(config_module, "application_directory", lambda: state_dir)
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        """
[logging]
enabled = true
level = "DEBUG"
file = "logs/agent.log"
log_prompts = false
debug_trace = true
max_bytes = 1234
backup_count = 2
""".strip(),
        encoding="utf-8",
    )
    config = load_config(config_file)
    assert config.logging.level == "DEBUG"
    assert config.logging.file == (state_dir / "logs" / "agent.log").resolve()
    assert config.logging.debug_trace is True
    assert config.logging.max_bytes == 1234
    assert config.logging.backup_count == 2
    assert config.mcp_servers == ()


def test_logging_file_rejects_absolute_paths(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f'[logging]\nfile = "{(tmp_path / "outside.log").as_posix()}"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="safe .log filename"):
        load_config(config_file)


def test_logging_file_rejects_parent_traversal(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text('[logging]\nfile = "../outside.log"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="safe .log filename"):
        load_config(config_file)


def test_load_model_context_length(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        """
[model]
provider = "openai"
model = "test-model"
base_url = "http://localhost:8000/v1"
context_length = 262144
""".strip(),
        encoding="utf-8",
    )
    assert load_config(config_file).model.context_length == 262_144


def test_model_retry_config_and_vision_inheritance(tmp_path: Path) -> None:
    from cli_agent.models.model import ModelRetryPolicy

    config_file = tmp_path / "config.toml"
    config_file.write_text("", encoding="utf-8")
    assert load_config(config_file).model.retry is None

    config_file.write_text(
        "[model.retry]\nmax_attempts = 3\ninitial_delay_seconds = 0.5\n"
        "backoff_multiplier = 3\nmax_delay_seconds = 8\n"
        "[vision]\nenabled = true\n",
        encoding="utf-8",
    )
    config = load_config(config_file)
    expected = ModelRetryPolicy(3, 0.5, 3, 8)
    assert config.model.retry == expected
    assert config.vision.resolve(config.model).retry == expected


def test_project_model_retry_partial_override_and_disable(tmp_path: Path) -> None:
    from cli_agent.models.model import ModelRetryPolicy

    config_file = tmp_path / "config.toml"
    config_file.write_text(
        "[model.retry]\nmax_attempts = 3\ninitial_delay_seconds = 2\n",
        encoding="utf-8",
    )
    project = tmp_path / ".cli-agent"
    project.mkdir()
    (project / "project.toml").write_text(
        "[model.retry]\nmax_attempts = 1\n", encoding="utf-8",
    )
    assert load_config(config_file, workspace=tmp_path).model.retry == ModelRetryPolicy(
        max_attempts=1, initial_delay_seconds=2,
    )


@pytest.mark.parametrize("content", [
    "[model]\nretry = true",
    "[model.retry]\nunknown = 2",
    "[model.retry]\nmax_attempts = 0",
    "[model.retry]\nmax_attempts = 11",
    "[model.retry]\nmax_attempts = true",
    "[model.retry]\ninitial_delay_seconds = -1",
    "[model.retry]\nbackoff_multiplier = 0",
    "[model.retry]\nmax_delay_seconds = 301",
])
def test_model_retry_invalid_config(tmp_path: Path, content: str) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=r"model\.retry"):
        load_config(config_file)


@pytest.mark.parametrize("value", [0, -1, '"invalid"', "true"])
def test_model_context_length_must_be_positive_integer(tmp_path: Path, value: str) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(f"[model]\ncontext_length = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="context_length"):
        load_config(config_file)


def test_load_config_rejects_string_security_flags(tmp_path: Path) -> None:
    logging_config_file = tmp_path / "logging-config.toml"
    logging_config_file.write_text('[logging]\nlog_prompts = "false"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="log_prompts"):
        load_config(logging_config_file)


def test_configure_logging_writes_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_dir = tmp_path / "state"
    monkeypatch.setattr(config_module, "application_directory", lambda: state_dir)
    config_file = tmp_path / "config.toml"
    config_file.write_text('[logging]\nfile = "agent.log"\n', encoding="utf-8")
    configure_logging(load_config(config_file).logging)
    logging.getLogger("cli_agent.test").info("tool_call name=example")
    log_file = process_log_file(state_dir / "logs" / "agent.log")
    assert "tool_call name=example" in log_file.read_text(encoding="utf-8")


def test_process_log_file_includes_pid(tmp_path: Path) -> None:
    assert process_log_file(tmp_path / "agent.log", pid=12345) == tmp_path / "agent-12345.log"
    assert process_log_file(tmp_path / "agent", pid=12345) == tmp_path / "agent-12345"


def test_cleanup_process_log_files_bounds_inactive_families(tmp_path: Path) -> None:
    base_file = tmp_path / "agent.log"
    old_log = process_log_file(base_file, pid=100)
    middle_log = process_log_file(base_file, pid=200)
    newest_log = process_log_file(base_file, pid=300)
    for index, path in enumerate((old_log, middle_log, newest_log), start=1):
        path.write_text(str(index), encoding="utf-8")
        _process_lock_file(path).write_bytes(_LOG_OWNER_MARKER)
        path.touch()
        path.stat()
    old_log.touch()
    middle_log.touch()
    newest_log.touch()

    # Establish deterministic modification ordering without sleeping.
    import os

    os.utime(old_log, (100, 100))
    os.utime(middle_log, (200, 200))
    os.utime(newest_log, (300, 300))

    _cleanup_process_log_files(base_file, current_pid=999, keep_inactive=2)

    assert not old_log.exists()
    assert middle_log.exists()
    assert newest_log.exists()


def test_cleanup_process_log_files_preserves_active_family(tmp_path: Path) -> None:
    base_file = tmp_path / "agent.log"
    active_log = process_log_file(base_file, pid=123)
    inactive_log = process_log_file(base_file, pid=456)
    active_log.write_text("active", encoding="utf-8")
    inactive_log.write_text("inactive", encoding="utf-8")

    active_lock = _FileLock(active_log.with_name(f"{active_log.name}.lock"))
    assert active_lock.acquire()
    active_lock.mark_owned()
    _process_lock_file(inactive_log).write_bytes(_LOG_OWNER_MARKER)
    try:
        _cleanup_process_log_files(base_file, current_pid=999, keep_inactive=0)
        assert active_log.exists()
        assert not inactive_log.exists()
    finally:
        active_lock.release()


def test_load_stdio_server_reference_is_name_only(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        """
[[mcp_servers]]
name = "special"
""".strip(),
        encoding="utf-8",
    )
    server = load_config(config_file).mcp_servers[0]
    assert server.name == "special"
    assert server.transport == "stdio"
    assert server.command is None
    assert server.args == ()
    assert server.env == {}


@pytest.mark.parametrize(
    "extra",
    [
        'transport = "stdio"',
        'command = "python"',
        'args = ["-m", "special.server"]',
        'compress_result = true',
    ],
)
def test_stdio_user_config_rejects_launch_or_runtime_settings(tmp_path: Path, extra: str) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f'[[mcp_servers]]\nname = "special"\n{extra}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="The stdio MCP server 'special' may be referenced in user configuration only"):
        load_config(config_file)


def test_load_streamable_http_server_without_authentication(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        """
[[mcp_servers]]
name = "external"
transport = "streamable_http"
url = "http://127.0.0.1:8001/mcp"

[mcp_servers.headers]
X-Client-Id = "cli-agent"
""".strip(),
        encoding="utf-8",
    )
    server = load_config(config_file).mcp_servers[0]
    assert server.transport == "streamable_http"
    assert server.url == "http://127.0.0.1:8001/mcp"
    assert server.command is None
    assert server.headers == {"X-Client-Id": "cli-agent"}


def test_http_server_rejects_process_options(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        """
[[mcp_servers]]
name = "invalid"
transport = "streamable_http"
url = "http://127.0.0.1:8001/mcp"
command = "python"
""".strip(),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="The HTTP MCP server 'invalid' must not contain command, args or env\\."):
        load_config(config_file)


def test_duplicate_mcp_server_names_are_rejected(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        """
[[mcp_servers]]
name = "same"

[[mcp_servers]]
name = "same"
""".strip(),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="MCP server names must be unique\\."):
        load_config(config_file)


def test_default_config_is_created_from_safe_packaged_template(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_file = tmp_path / "state" / "config.toml"
    monkeypatch.setattr(config_module, "default_config_file", lambda: config_file)
    config = load_config()
    assert config_file.is_file()
    assert config.mcp_servers == ()
    assert config.okf is None
    content = config_file.read_text(encoding="utf-8")
    active_lines = {
        line.strip()
        for line in content.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert "[network]" not in active_lines
    assert not any(line.startswith("allow_untrusted_stdio") for line in active_lines)
    assert "# [[mcp_servers]]" in content
    assert "# [knowledge]" in content
    assert '# builtin = "okf"' in content
    assert "# [okf]" not in content


def test_existing_default_config_is_not_overwritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_file = tmp_path / "config.toml"
    original = """
[model]
provider = "ollama"
model = "custom-model"
base_url = "http://localhost:11434"
""".strip()
    config_file.write_text(original, encoding="utf-8")
    monkeypatch.setattr(config_module, "default_config_file", lambda: config_file)
    config = load_config()
    assert config.model.model == "custom-model"
    assert config_file.read_text(encoding="utf-8") == original


def test_missing_explicit_config_fails_closed_and_is_not_created(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "custom" / "config.toml"

    with pytest.raises(FileNotFoundError, match="Explizit angegebene"):
        load_config(config_file)

    assert not config_file.exists()



def test_okf_reserves_mcp_server_name_when_knowledge_is_configured(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        """
[okf]
repository = "knowledge"

[[mcp_servers]]
name = "okf"
""".strip(),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Servername 'okf' ist reserviert"):
        load_config(config_file)



def test_pdf_page_limit_from_toml(tmp_path):
    config_path = tmp_path / "config.toml"
    config_path.write_text("[pdf]\nmax_pdf_pages = 250\n", encoding="utf-8")
    assert load_config(config_path).max_pdf_pages == 250


@pytest.mark.parametrize("value", ["0", "-1", "true", '"100"', "2001"])
def test_pdf_page_limit_rejects_invalid_config(tmp_path, value):
    config_path = tmp_path / "config.toml"
    config_path.write_text(f"[pdf]\nmax_pdf_pages = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="max_pdf_pages"):
        load_config(config_path)


@pytest.mark.parametrize("name", ["knowledge_reentry", "KNOWLEDGE_REENTRY"])
def test_internal_knowledge_reentry_mcp_name_reserved(tmp_path: Path, name: str) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f'[[mcp_servers]]\nname = "{name}"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="knowledge_reentry"):
        load_config(config_file)


def test_evidence_state_does_not_require_a_config_option(tmp_path: Path) -> None:
    path = tmp_path / "agent.toml"
    path.write_text("", encoding="utf-8")
    assert load_config(path).agent.timezone is None
    # Evidence is always on where tools exist; stale opt-in configs are rejected.
    path.write_text("[agent]\nevidence_state = true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="\\[agent\\] contains unknown options\\."):
        load_config(path)


def test_mcp_tool_timeout_default_and_configured(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    assert load_config(path).agent.mcp_tool_timeout == 600.0
    path.write_text("[agent]\nmcp_tool_timeout = 900.5\n", encoding="utf-8")
    assert load_config(path).agent.mcp_tool_timeout == 900.5


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "true", '"600"'])
def test_invalid_mcp_tool_timeout(tmp_path, value):
    path = tmp_path / "config.toml"
    path.write_text(f"[agent]\nmcp_tool_timeout = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="agent.mcp_tool_timeout"):
        load_config(path)


def test_planning_config_defaults_and_override(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    config = load_config(path)
    assert config.agent.planning_enabled is False
    assert config.agent.max_planning_tool_calls == 10
    path.write_text("[agent]\nplanning_enabled = true\nmax_planning_tool_calls = 3\n", encoding="utf-8")
    config = load_config(path)
    assert config.agent.planning_enabled is True
    assert config.agent.max_planning_tool_calls == 3


@pytest.mark.parametrize("line", [
    "planning_enabled = 1", 'planning_enabled = "true"',
    "max_planning_tool_calls = -1", "max_planning_tool_calls = true",
    "max_planning_tool_calls = 2.5",
])
def test_invalid_planning_config(tmp_path, line):
    path = tmp_path / "config.toml"
    path.write_text("[agent]\n" + line + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="agent.(planning_enabled|max_planning_tool_calls)"):
        load_config(path)


def test_additional_knowledge_limit_user_and_project_configuration(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    assert load_config(path).agent.max_additional_knowledge_calls == 5
    path.write_text("[agent]\nmax_additional_knowledge_calls = 10\nplanning_enabled = true\n", encoding="utf-8")
    assert load_config(path).agent.max_additional_knowledge_calls == 10
    workspace = tmp_path / "workspace"
    folder = workspace / ".cli-agent"
    folder.mkdir(parents=True)
    (folder / "project.toml").write_text("[agent]\nmax_additional_knowledge_calls = 0\n", encoding="utf-8")
    config = load_config(path, workspace=workspace)
    assert config.agent.max_additional_knowledge_calls == 0
    assert config.agent.planning_enabled is True
    assert load_config(path).agent.max_additional_knowledge_calls == 10


@pytest.mark.parametrize("value", ["-1", "true", "1.5", '"10"'])
def test_invalid_additional_knowledge_limit(tmp_path, value):
    path = tmp_path / "config.toml"
    path.write_text(f"[agent]\nmax_additional_knowledge_calls = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="agent.max_additional_knowledge_calls"):
        load_config(path)

@pytest.mark.parametrize("filename", [".", "logs", "logs/.", "config.toml", "logs/../../foreign.log", "other/agent.log", "NUL.log", "agent.log:stream"])
def test_logging_rejects_non_log_namespace(tmp_path, monkeypatch, filename):
    monkeypatch.setattr(config_module, "application_directory", lambda: tmp_path / "state")
    config_file = tmp_path / "config.toml"
    config_file.write_text(f'[logging]\nfile = "{filename}"\n')
    with pytest.raises(ValueError, match="safe .log filename"):
        load_config(config_file)
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("override", ['file = "."', 'max_bytes = 1', 'backup_count = 0'])
def test_project_cannot_select_log_storage_or_retention(tmp_path, monkeypatch, override):
    state = tmp_path / "state"
    monkeypatch.setattr(config_module, "application_directory", lambda: state)
    workspace = tmp_path / "workspace"
    (workspace / ".cli-agent").mkdir(parents=True)
    (workspace / ".cli-agent" / "project.toml").write_text("[logging]\n" + override)
    config_file = tmp_path / "config.toml"
    config_file.write_text("")
    with pytest.raises(ValueError, match="Project .*logging"):
        load_config(config_file, workspace=workspace)
    assert not state.exists()


def test_default_log_dir_is_dedicated(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "application_directory", lambda: tmp_path / "state")
    config_file = tmp_path / "config.toml"
    config_file.write_text("")
    assert load_config(config_file).logging.file == tmp_path.resolve() / "state/logs/cli-agent.log"


def test_evidence_compaction_defaults_and_config(tmp_path):
    from cli_agent.evidence.compaction import EvidenceCompactionConfig

    config_file = tmp_path / "config.toml"
    config_file.write_text("")
    assert load_config(config_file).agent.evidence_compaction == EvidenceCompactionConfig(5120, 32768, 3)
    config_file.write_text("[agent.evidence_compaction]\nimmediate_threshold_bytes = 1234\n"
                           "visible_result_budget_bytes = 0\nkeep_recent_tool_results = 0\n")
    assert load_config(config_file).agent.evidence_compaction == EvidenceCompactionConfig(1234, 0, 0)


@pytest.mark.parametrize("line", [
    "immediate_threshold_bytes = -1", "visible_result_budget_bytes = true",
    "keep_recent_tool_results = 1.5", 'keep_recent_tool_results = "3"', "typo = 1",
])
def test_evidence_compaction_rejects_bad_options(tmp_path, line):
    config_file = tmp_path / "config.toml"
    config_file.write_text("[agent.evidence_compaction]\n" + line)
    with pytest.raises(ValueError, match="agent.evidence_compaction"):
        load_config(config_file)
