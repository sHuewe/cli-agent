"""Workspace project override, private prompt, and MCP-path regression tests."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from cli_agent.settings.config import load_config
from cli_agent.settings.project_config import (
    merge_project_overrides,
    read_project_overrides,
    read_project_system_prompt,
)
from cli_agent.platform.os_operations import AllowedPath, Workspace, WorkspaceError
from cli_agent.settings.config import McpServerConfig


def _project(tmp_path: Path, text: str) -> Path:
    folder = tmp_path / ".cli-agent"
    folder.mkdir(exist_ok=True)
    (folder / "project.toml").write_text(text, encoding="utf-8")
    return folder


def test_project_config_overrides_only_explicit_nested_fields(tmp_path: Path):
    global_config = tmp_path / "global.toml"
    global_config.write_text(
        '[agent]\ntimezone = "Europe/Berlin"\n'
        '[model]\nprovider = "openai"\nmodel = "base"\n'
        'base_url = "http://localhost:11434/v1"\ntimeout = 75\n'
        '[pdf]\nmax_pdf_pages = 200\n',
        encoding="utf-8",
    )
    folder = _project(
        tmp_path, '[model]\nmodel = "project-model"\n'
        '[agent]\nsystem_prompt = "system.md"\n',
    )
    (folder / "system.md").write_text("You are a time-series analyst.", encoding="utf-8")

    base = load_config(global_config)
    effective = load_config(global_config, workspace=tmp_path)
    assert base.model.model == "base"
    assert effective.model.model == "project-model"
    assert effective.model.provider == "openai"
    assert effective.model.timeout == 75
    assert effective.model.base_url == "http://localhost:11434/v1"
    assert effective.agent.timezone == "Europe/Berlin"
    assert effective.agent.system_prompt == "system.md"
    assert effective.max_pdf_pages == 200
    assert read_project_system_prompt(tmp_path, effective.agent.system_prompt) == (
        "You are a time-series analyst."
    )


@pytest.mark.parametrize("evidence,sub_runs", [(True, True), (True, False), (False, True), (False, False)])
def test_project_capability_flags(tmp_path, evidence, sub_runs):
    global_config = tmp_path / "global.toml"
    global_config.write_text("[agent]\nevidence_enabled = false\nsub_runs_enabled = false\n")
    _project(tmp_path, f"[agent]\nevidence_enabled = {str(evidence).lower()}\n"
             f"sub_runs_enabled = {str(sub_runs).lower()}\n")
    config = load_config(global_config, workspace=tmp_path)
    assert config.agent.evidence_enabled is evidence
    assert config.agent.sub_runs_enabled is sub_runs


@pytest.mark.parametrize("key", ["evidence_enabled", "sub_runs_enabled"])
def test_project_capability_flags_require_boolean(tmp_path, key):
    global_config = tmp_path / "global.toml"
    global_config.write_text("")
    _project(tmp_path, f'[agent]\n{key} = "false"\n')
    with pytest.raises(ValueError, match="must be a boolean"):
        load_config(global_config, workspace=tmp_path)


def test_absent_project_config_preserves_global_config(tmp_path: Path):
    global_config = tmp_path / "config.toml"
    global_config.write_text("[model]\nmodel = 'unchanged'\n", encoding="utf-8")
    assert read_project_overrides(tmp_path) == {}
    assert load_config(global_config, workspace=tmp_path) == load_config(global_config)
    assert read_project_system_prompt(tmp_path, None) is None


def test_nested_tables_are_merged_but_arrays_are_replaced():
    base = {"model": {"provider": "openai", "model": "base"},
            "mcp_servers": [{"name": "old"}]}
    overlay = {"model": {"model": "new"}, "mcp_servers": [{"name": "new"}]}
    assert merge_project_overrides(base, overlay) == {
        "model": {"provider": "openai", "model": "new"},
        "mcp_servers": [{"name": "new"}],
    }
    assert base["model"]["model"] == "base"


@pytest.mark.parametrize("value", [
    "../system.md", "/tmp/system.md", "folder/system.md",
    r"folder\\system.md", "C:system.md", "", ".", "..", " system.md ",
])
def test_system_prompt_rejects_unsafe_filenames(tmp_path: Path, value: str):
    with pytest.raises(ValueError, match="filename directly"):
        read_project_system_prompt(tmp_path, value)


def test_system_prompt_missing_empty_or_oversized_fails_closed(tmp_path: Path):
    folder = _project(tmp_path, '[agent]\nsystem_prompt = "system.md"\n')
    with pytest.raises(FileNotFoundError):
        read_project_system_prompt(tmp_path, "system.md")
    (folder / "system.md").write_text("  ", encoding="utf-8")
    with pytest.raises(ValueError, match="must not be empty"):
        read_project_system_prompt(tmp_path, "system.md")
    (folder / "system.md").write_bytes(b"a" * (256 * 1024 + 1))
    with pytest.raises(ValueError, match="exceeds"):
        read_project_system_prompt(tmp_path, "system.md")


def test_project_toml_invalid_utf8_or_unexpected_agent_field_fails(tmp_path: Path):
    folder = _project(tmp_path, '[agent]\nunknown = true\n')
    global_config = tmp_path / "global.toml"
    global_config.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="unknown options"):
        load_config(global_config, workspace=tmp_path)
    (folder / "project.toml").write_bytes(bytes([255]))
    with pytest.raises(ValueError, match="UTF-8"):
        load_config(global_config, workspace=tmp_path)


def test_symlinked_private_prompt_is_rejected(tmp_path: Path):
    folder = _project(tmp_path, '[agent]\nsystem_prompt = "system.md"\n')
    target = tmp_path / "other.md"
    target.write_text("other", encoding="utf-8")
    link = folder / "system.md"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation not available")
    with pytest.raises(ValueError, match="symlink"):
        read_project_system_prompt(tmp_path, "system.md")


def test_private_root_files_remain_hidden_with_allowed_data_checkpoints(tmp_path: Path):
    folder = _project(tmp_path, '[agent]\nsystem_prompt = "system.md"\n')
    (folder / "system.md").write_text("private prompt", encoding="utf-8")
    data = folder / "mcp-data-123"
    data.mkdir()
    (data / "checkpoint.json").write_text('{"value": 7}', encoding="utf-8")
    workspace = Workspace.from_directory(
        tmp_path, McpServerConfig(name="data", config={"allow_write_files": True}),
        allowed_paths=(AllowedPath(data, "write"),),
    )
    assert "checkpoint.json" in workspace.list_files(".cli-agent/mcp-data-123")
    assert '"value": 7' in workspace.read_file(".cli-agent/mcp-data-123/checkpoint.json")
    workspace.write_file(".cli-agent/mcp-data-123/checkpoint.json", '{"value": 8}')
    assert '"value": 8' in workspace.read_file(".cli-agent/mcp-data-123/checkpoint.json")
    with pytest.raises(WorkspaceError):
        workspace.read_file(".cli-agent/project.toml")
    with pytest.raises(WorkspaceError):
        workspace.read_file(".cli-agent/system.md")


def test_direct_private_files_cannot_be_exposed_even_when_parent_allowed(tmp_path: Path):
    folder = _project(tmp_path, '[agent]\nsystem_prompt = "system.md"\n')
    (folder / "system.md").write_text("secret", encoding="utf-8")
    data = folder / "mcp-data-123"
    data.mkdir()
    (data / "rows.json").write_text('{"x": 1}', encoding="utf-8")
    workspace = Workspace.from_directory(
        tmp_path, McpServerConfig(name="os", config={"allow_write_files": True}),
        allowed_paths=(AllowedPath(folder, "write"), AllowedPath(data, "write")),
    )
    with pytest.raises(WorkspaceError):
        workspace.read_file(".cli-agent/system.md")
    with pytest.raises(WorkspaceError):
        workspace.read_file(".cli-agent/project.toml")
    assert '"x": 1' in workspace.read_file(".cli-agent/mcp-data-123/rows.json")

def test_one_shot_preparation_receives_merged_config_and_prompt(tmp_path: Path):
    from cli_agent.platform.execution import (
        ExecutionDependencies, OneShotRunOptions, prepare_agent,
    )
    from cli_agent.settings.admin_config import AdminConfig

    global_config = tmp_path / "global.toml"
    global_config.write_text(
        '[model]\nprovider = "openai"\nmodel = "base"\n'
        'base_url = "http://localhost:11434/v1"\n', encoding="utf-8",
    )
    folder = _project(
        tmp_path,
        '[model]\nmodel = "project-model"\n'
        '[agent]\nsystem_prompt = "system.md"\n',
    )
    (folder / "system.md").write_text("You are a project analyst.", encoding="utf-8")
    captured = {}

    class Agent:
        def __init__(self, workspace, model_client, servers, **kwargs):
            captured.update(kwargs)

    deps = ExecutionDependencies(
        load_config=lambda path: load_config(path),
        load_admin_config=AdminConfig,
        configure_logging=lambda config: None,
        create_model_client=lambda *args, **kwargs: object(),
        agent_type=Agent,
    )
    prepared = prepare_agent(
        OneShotRunOptions(workspace=tmp_path, prompt="work", config_file=global_config, model="cli-model"),
        dependencies=deps,
    )
    assert prepared.config.model.model == "cli-model"  # CLI > project > global.
    assert load_config(global_config, workspace=tmp_path).model.model == "project-model"
    assert prepared.config.model.provider == "openai"
    assert captured["system_prompt"] == "You are a project analyst."


def test_main_and_sub_run_inherit_project_prompt_without_removing_internal_rules(
    tmp_path: Path, monkeypatch,
):
    import asyncio
    import json
    from cli_agent.runtime.agent import CliAgent
    from cli_agent.native.provider import NativeOllamaClient
    from cli_agent.state.sub_runs import execute_sub_run
    import cli_agent.runtime.product_phase as product_phase

    agent = CliAgent(
        tmp_path, NativeOllamaClient(base_url="http://localhost:11434/v1", model="test", api_key=None),
        (), system_prompt="You are a project analyst.",
    )
    prompt = agent._build_system_prompt()
    assert "You are a project analyst." in prompt
    assert "You are a local CLI assistant." not in prompt
    assert "Current local time:" in prompt
    seen = []

    async def fake_run_model_loop(agent, *, messages, **kwargs):
        seen.append(messages[0]["content"])
        return json.dumps({
            "status": "partial", "summary": "No verified findings.",
            "evidence_ids": [], "confidence": "low", "uncertainties": [],
        })

    monkeypatch.setattr(product_phase, "run_product_phase", fake_run_model_loop)
    asyncio.run(execute_sub_run(agent, {
        "task": "Inspect only one small time-series dataset and report its coverage.",
        "skills": [],
    }))
    assert len(seen) == 1
    assert "You are a project analyst." in seen[0]
    assert "You are a local CLI assistant." not in seen[0]
    assert "Sub-runs have no local plan;" in seen[0]
    assert "Evidence is independent of planning" in seen[0]
    assert "do not change the coordinator plan or delegate further." in seen[0]


def test_os_mcp_subprocess_reads_effective_project_pdf_limit(tmp_path: Path, monkeypatch):
    """The spawned OS MCP process must not fall back to global PDF settings."""
    from types import SimpleNamespace
    from cli_agent.platform import os_mcp_server

    global_config = tmp_path / "global.toml"
    global_config.write_text("[pdf]\nmax_pdf_pages = 100\n", encoding="utf-8")
    _project(tmp_path, "[pdf]\nmax_pdf_pages = 200\n")
    captured = {}

    monkeypatch.setattr(os_mcp_server, "parse_args", lambda: SimpleNamespace(
        project_directory=tmp_path, config_file=global_config, access="read",
        protected_path=[], mutation_protected_path=[], path_policy_file=None,
        max_pdf_pages=None, sdk_configless=False,
    ))
    monkeypatch.setattr(os_mcp_server, "configure_logging", lambda *_a, **_k: None)
    monkeypatch.setattr(os_mcp_server, "vision_config_from_environment", lambda: None)
    monkeypatch.setattr(
        os_mcp_server.Workspace, "from_directory",
        lambda directory, mcp_config, **_kwargs:
            captured.setdefault("mcp_config", mcp_config) or object(),
    )
    monkeypatch.setattr(
        os_mcp_server, "create_server",
        lambda *_a, **_k: SimpleNamespace(run=lambda **_options: None),
    )
    os_mcp_server.main()
    assert captured["mcp_config"].config["max_pdf_pages"] == 200


def test_data_mcp_subprocess_reads_effective_project_logging(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from cli_agent.data import data_mcp_server

    global_config = tmp_path / "global.toml"
    global_config.write_text("[logging]\nenabled = true\n", encoding="utf-8")
    _project(tmp_path, "[logging]\nenabled = false\n")
    observed = []
    monkeypatch.setattr(data_mcp_server, "parse_args", lambda: SimpleNamespace(
        project_directory=tmp_path, config_file=global_config, access="none",
        protected_path=[], mutation_protected_path=[], path_policy_file=None,
        sdk_configless=False,
    ))
    monkeypatch.setattr(
        data_mcp_server, "configure_logging",
        lambda logging, **_kwargs: observed.append(logging.enabled),
    )
    monkeypatch.setattr(data_mcp_server, "DataOperations", lambda workspace: object())
    monkeypatch.setattr(
        data_mcp_server, "create_server",
        lambda *_a, **_k: SimpleNamespace(run=lambda **_options: None),
    )
    data_mcp_server.main()
    assert observed == [False]


def test_sdk_configless_os_subprocess_ignores_project_overlay(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from cli_agent.platform import os_mcp_server

    _project(tmp_path, "[pdf]\nmax_pdf_pages = 200\n")
    captured = {}
    monkeypatch.setattr(os_mcp_server, "parse_args", lambda: SimpleNamespace(
        project_directory=tmp_path, config_file=None, access="read",
        protected_path=[], mutation_protected_path=[], path_policy_file=None,
        max_pdf_pages=350, sdk_configless=True,
    ))
    monkeypatch.setattr(os_mcp_server, "configure_logging", lambda *_a, **_k: None)
    monkeypatch.setattr(os_mcp_server, "vision_config_from_environment", lambda: None)
    monkeypatch.setattr(
        os_mcp_server.Workspace, "from_directory",
        lambda _directory, mcp_config, **_kwargs:
            captured.setdefault("mcp_config", mcp_config) or object(),
    )
    monkeypatch.setattr(
        os_mcp_server, "create_server",
        lambda *_a, **_k: SimpleNamespace(run=lambda **_options: None),
    )
    os_mcp_server.main()
    assert captured["mcp_config"].config["max_pdf_pages"] == 350


def test_project_ui_settings_are_merged_field_by_field(tmp_path: Path):
    global_config = tmp_path / "global.toml"
    global_config.write_text(
        '[ui]\ntitle = "Global title"\ndefault_language = "en"\n'
        '[ui.buttons]\nnew_session = false\nend_session = false\n'
        '[ui.buttons.commands]\ntokens = false\n',
        encoding="utf-8",
    )
    _project(
        tmp_path,
        '[ui]\ntitle = "Projektübersicht"\ndefault_language = "de"\n'
        '[ui.buttons]\nend_session = true\nlanguage_selector = false\n'
        '[ui.buttons.commands]\nclear_web_context = false\n',
    )
    ui = load_config(global_config, workspace=tmp_path).ui
    assert ui.title == "Projektübersicht"
    assert ui.default_language == "de"
    assert not ui.buttons.new_session
    assert ui.buttons.end_session
    assert not ui.buttons.language_selector
    assert not ui.buttons.commands.tokens
    assert not ui.buttons.commands.clear_web_context
    assert ui.buttons.commands.enable


@pytest.mark.parametrize("definition", [
    '[ui]\ntitle = ""',
    '[ui]\ntitle = " unsafe "',
    '[ui]\ntitle = 3',
    '[ui]\ntitle = "a\\nb"',
    '[ui]\ndefault_language = "not-a-language"',
    '[ui]\ndefault_language = 2',
    '[ui]\nunknown = true',
    '[ui.buttons]\nnew_session = "false"',
    '[ui.buttons]\nlanguage_selector = 1',
    '[ui.buttons]\nunknown = false',
    '[ui.buttons.commands]\ntokens = "false"',
    '[ui.buttons.commands]\nunknown = false',
])
def test_project_ui_rejects_invalid_settings(tmp_path: Path, definition: str):
    global_config = tmp_path / "global.toml"
    global_config.write_text("", encoding="utf-8")
    _project(tmp_path, definition)
    with pytest.raises(ValueError, match="ui"):
        load_config(global_config, workspace=tmp_path)



@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
def test_project_ui_template_is_loaded_as_trusted_private_file(
    tmp_path: Path, line_ending: str,
):
    from cli_agent.settings.project_config import read_project_ui_template

    global_config = tmp_path / "config.toml"
    global_config.write_text("", encoding="utf-8")
    folder = _project(tmp_path, '[ui]\ntemplate = "ui/overview.html"\n')
    ui_dir = folder / "ui"
    ui_dir.mkdir()
    template = (
        '{% extends "cli_agent/index.html" %}' + line_ending +
        '{% block footer %}My project{% endblock %}'
    )
    # Write exact bytes: Path.write_text() translates LF to CRLF on Windows,
    # whereas the project template reader intentionally preserves newlines.
    (ui_dir / "overview.html").write_bytes(template.encode("utf-8"))
    effective = load_config(global_config, workspace=tmp_path)
    assert effective.ui.template == "ui/overview.html"
    assert read_project_ui_template(tmp_path, effective.ui.template) == template


@pytest.mark.parametrize("value", [
    "../secret.html", "/tmp/secret.html", "ui/../../secret.html",
    "ui/subdir/file.html", "ui/file.txt", "ui\\\\file.html", "",
])
def test_project_ui_rejects_unsafe_template_names(tmp_path: Path, value: str):
    global_config = tmp_path / "config.toml"
    global_config.write_text("", encoding="utf-8")
    _project(tmp_path, '[ui]\ntemplate = ' + __import__("json").dumps(value) + '\n')
    with pytest.raises(ValueError, match="ui.template"):
        load_config(global_config, workspace=tmp_path)


def test_project_ui_template_mcp_access_is_protected(tmp_path: Path):
    from cli_agent.settings.project_config import read_project_ui_template

    ui_dir = tmp_path / ".cli-agent" / "ui"
    ui_dir.mkdir(parents=True)
    (ui_dir / "custom.html").write_text("Hello", encoding="utf-8")
    workspace = Workspace.from_directory(
        tmp_path, McpServerConfig(name="os", config={"allow_write_files": True}),
    )
    assert read_project_ui_template(tmp_path, "ui/custom.html") == "Hello"
    with pytest.raises(WorkspaceError):
        workspace._reject_protected_read(ui_dir / "custom.html")
    with pytest.raises(WorkspaceError):
        workspace._reject_protected_mutation(ui_dir / "custom.html")



def test_ui_theme_and_stylesheets_project_overrides(tmp_path: Path):
    global_config = tmp_path / "global.toml"
    global_config.write_text(
        '[ui]\ntheme = "bright"\nstylesheets = ["ui/global.css"]\n',
        encoding="utf-8",
    )
    _project(tmp_path, '[ui]\ntheme = "dark"\nstylesheets = ["ui/brand.css", "ui/layout.css"]\n')
    effective = load_config(global_config, workspace=tmp_path)
    assert effective.ui.theme == "dark"
    assert effective.ui.stylesheets == ("ui/brand.css", "ui/layout.css")


@pytest.mark.parametrize("value", [
    'theme = "auto"',
    'theme = "Dark"',
    'theme = true',
    'stylesheets = "ui/custom.css"',
    'stylesheets = ["../evil.css"]',
    'stylesheets = ["/etc/passwd"]',
    'stylesheets = ["ui/nested/custom.css"]',
    'stylesheets = ["ui/custom.css", "ui/custom.css"]',
    'stylesheets = [false]',
    'stylesheets = [' + ', '.join('"ui/file%d.css"' % x for x in range(9)) + ']',
])
def test_ui_theme_rejects_invalid_project_configuration(tmp_path: Path, value: str):
    cfg = tmp_path / "config.toml"
    cfg.write_text("", encoding="utf-8")
    _project(tmp_path, "[ui]\n" + value + "\n")
    with pytest.raises(ValueError, match="ui.theme|ui.stylesheets"):
        load_config(cfg, workspace=tmp_path)


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
def test_project_ui_stylesheets_preserve_bytes_and_order(tmp_path: Path, line_ending: str):
    from cli_agent.settings.project_config import read_project_ui_stylesheets

    ui_dir = tmp_path / ".cli-agent" / "ui"
    ui_dir.mkdir(parents=True)
    theme = (":root {" + line_ending + "  --app-accent: #345;" + line_ending + "}")
    (ui_dir / "branding.css").write_bytes(theme.encode("utf-8"))
    (ui_dir / "overrides.css").write_bytes(b"header { border: 0; }")
    stylesheets = read_project_ui_stylesheets(
        tmp_path, ("ui/branding.css", "ui/overrides.css"),
    )
    assert list(stylesheets) == ["branding.css", "overrides.css"]
    assert stylesheets["branding.css"] == theme
    assert stylesheets["overrides.css"] == "header { border: 0; }"


def test_project_ui_stylesheet_is_protected_from_workspace_mcp(tmp_path: Path):
    from cli_agent.settings.project_config import read_project_ui_stylesheets

    ui_dir = tmp_path / ".cli-agent" / "ui"
    ui_dir.mkdir(parents=True)
    filename = ui_dir / "custom.css"
    filename.write_bytes(b"body { color: red; }")
    workspace = Workspace.from_directory(
        tmp_path, McpServerConfig(name="os", config={"allow_write_files": True}),
    )
    assert read_project_ui_stylesheets(tmp_path, ("ui/custom.css",)) == {
        "custom.css": "body { color: red; }",
    }
    with pytest.raises(WorkspaceError):
        workspace._reject_protected_read(filename)
    with pytest.raises(WorkspaceError):
        workspace._reject_protected_mutation(filename)



@pytest.mark.parametrize("value", [
    'icon = 7',
    'icon = false',
    'icon = " too much "',
    'icon = "this label is much too long"',
    'icon = "bad\\nicon"',
])
def test_ui_rejects_invalid_app_icons(tmp_path: Path, value: str):
    global_config = tmp_path / "global.toml"
    global_config.write_text("", encoding="utf-8")
    _project(tmp_path, "[ui]\n" + value + "\n")
    with pytest.raises(ValueError, match="ui.icon"):
        load_config(global_config, workspace=tmp_path)


def test_project_ui_app_icon_override(tmp_path: Path):
    global_config = tmp_path / "global.toml"
    global_config.write_text('[ui]\nicon = "X"\n', encoding="utf-8")
    _project(tmp_path, '[ui]\nicon = "⚡"\n')
    assert load_config(global_config, workspace=tmp_path).ui.icon == "⚡"


def test_image_icon_file_validation_and_workspace_privacy(tmp_path: Path):
    import base64
    from cli_agent.settings.project_config import read_project_ui_icon

    cfg = tmp_path / "config.toml"
    cfg.write_text("", encoding="utf-8")
    folder = _project(tmp_path, '[ui]\nicon = "ui/logo.png"\n')
    ui_dir = folder / "ui"
    ui_dir.mkdir()
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6lCkAAAAASUVORK5CYII="
    )
    image = ui_dir / "logo.png"
    image.write_bytes(png)
    assert load_config(cfg, workspace=tmp_path).ui.icon == "ui/logo.png"
    assert read_project_ui_icon(tmp_path, "ui/logo.png") == ("logo.png", png, "image/png")
    assert read_project_ui_icon(tmp_path, "⚡") is None
    workspace = Workspace.from_directory(
        tmp_path, McpServerConfig(name="os", config={"allow_write_files": True}),
    )
    with pytest.raises(WorkspaceError):
        workspace._reject_protected_read(image)
    with pytest.raises(WorkspaceError):
        workspace._reject_protected_mutation(image)


@pytest.mark.parametrize("name", [
    "ui/../secret.png", "ui/a/b.png", "/tmp/a.png", "ui/a.svg",
    "ui/a.gif", "ui/a.html", "ui/a.PNG", "ui/a.png?x=1",
    "https://example.org/a.png",
])
def test_image_icon_rejects_unsafe_config_paths(tmp_path: Path, name: str):
    import json
    cfg = tmp_path / "config.toml"
    cfg.write_text("", encoding="utf-8")
    _project(tmp_path, "[ui]\nicon = " + json.dumps(name) + "\n")
    with pytest.raises(ValueError, match="ui.icon"):
        load_config(cfg, workspace=tmp_path)


def test_image_icon_rejects_invalid_file_and_links(tmp_path: Path):
    from cli_agent.settings.project_config import read_project_ui_icon
    ui_dir = tmp_path / ".cli-agent" / "ui"
    ui_dir.mkdir(parents=True)
    image = ui_dir / "logo.png"
    image.write_bytes(b"not-a-png")
    with pytest.raises(ValueError, match="contents do not match"):
        read_project_ui_icon(tmp_path, "ui/logo.png")
    image.write_bytes(b"x" * (1024 * 1024 + 1))
    with pytest.raises(ValueError, match="exceeds"):
        read_project_ui_icon(tmp_path, "ui/logo.png")
    image.unlink()
    try:
        image.symlink_to(tmp_path / "another.png")
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks not available")
    with pytest.raises(ValueError, match="symlink|junction"):
        read_project_ui_icon(tmp_path, "ui/logo.png")


@pytest.mark.parametrize("setting", [
    "show_metadata = 1",
    'show_metadata = "false"',
    "show_metadata = []",
])
def test_project_ui_rejects_non_boolean_metadata_visibility(
    tmp_path: Path, setting: str,
):
    config_file = tmp_path / "global.toml"
    config_file.write_text("", encoding="utf-8")
    _project(tmp_path, "[ui]\n" + setting + "\n")
    with pytest.raises(ValueError, match="ui.show_metadata"):
        load_config(config_file, workspace=tmp_path)


def test_project_ui_metadata_visibility_inherits_from_global_config(tmp_path: Path):
    config_file = tmp_path / "global.toml"
    config_file.write_text('[ui]\nshow_metadata = false\ntitle = "Global"\n', encoding="utf-8")
    _project(tmp_path, '[ui]\ntitle = "Project"\n')
    ui = load_config(config_file, workspace=tmp_path).ui
    assert ui.title == "Project"
    assert ui.show_metadata is False
    _project(tmp_path, "[ui]\nshow_metadata = true\n")
    assert load_config(config_file, workspace=tmp_path).ui.show_metadata is True


def test_project_ui_mixed_button_syntax_and_label_overrides(tmp_path: Path):
    global_config = tmp_path / "global.toml"
    global_config.write_text(
        '[ui.buttons]\nnew_session = false\nreset_history = false\n'
        '[ui.buttons.commands]\ntokens = true\n',
        encoding="utf-8",
    )
    _project(
        tmp_path,
        '[ui.buttons]\nlist_sessions = false\n'
        '[ui.buttons.reset_history]\nlabel = "Neu"\n'
        '[ui.buttons.commands.tokens]\nlabel = "Verbrauch"\n',
    )
    buttons = load_config(global_config, workspace=tmp_path).ui.buttons
    assert not buttons.new_session
    assert not buttons.list_sessions
    assert not buttons.reset_history  # Global visibility survives label-only override
    assert buttons.end_session
    assert buttons.labels == {"reset_history": "Neu"}
    assert buttons.commands.tokens
    assert buttons.commands.labels == {"tokens": "Verbrauch"}


def test_project_ui_visibility_override_preserves_global_label(tmp_path: Path):
    global_config = tmp_path / "global.toml"
    global_config.write_text(
        '[ui.buttons.reset_history]\nlabel = "Neu"\nvisible = false\n'
        '[ui.buttons.commands.tokens]\nlabel = "Tokens today"\nvisible = false\n',
        encoding="utf-8",
    )
    _project(
        tmp_path,
        '[ui.buttons]\nreset_history = true\n'
        '[ui.buttons.commands]\ntokens = true\n',
    )
    buttons = load_config(global_config, workspace=tmp_path).ui.buttons
    assert buttons.reset_history
    assert buttons.labels["reset_history"] == "Neu"
    assert buttons.commands.tokens
    assert buttons.commands.labels["tokens"] == "Tokens today"


def test_project_ui_button_settings_table_defaults_and_boolean_compatibility(tmp_path: Path):
    config = tmp_path / "global.toml"
    config.write_text("", encoding="utf-8")
    _project(
        tmp_path,
        '[ui.buttons]\nnew_session = false\n'
        '[ui.buttons.reset_history]\nlabel = "Neu"\n'
        '[ui.buttons.commands]\nenable = false\n'
        '[ui.buttons.commands.tokens]\nlabel = "Verbrauch"\n',
    )
    buttons = load_config(config, workspace=tmp_path).ui.buttons
    assert buttons.new_session is False
    assert buttons.reset_history is True
    assert buttons.labels["reset_history"] == "Neu"
    assert buttons.commands.enable is False
    assert buttons.commands.tokens is True
    assert buttons.commands.labels["tokens"] == "Verbrauch"


@pytest.mark.parametrize("definition,expected_error", [
    ('[ui.buttons.reset_history]\nvisible = "false"\n', "ui.buttons.reset_history.visible"),
    ('[ui.buttons.reset_history]\nlabel = ""\n', "ui.buttons.reset_history.label"),
    ('[ui.buttons.reset_history]\nlabel = " blank "\n', "ui.buttons.reset_history.label"),
    ('[ui.buttons.reset_history]\nlabel = 42\n', "ui.buttons.reset_history.label"),
    ('[ui.buttons.reset_history]\nunknown = true\n', "ui.buttons.reset_history"),
    ('[ui.buttons.reset_history]\nlabel = "x"\nvisible = 1\n', "ui.buttons.reset_history.visible"),
    ('[ui.buttons]\nnew_session = 42\n', "ui.buttons.new_session"),
    ('[ui.buttons.commands.tokens]\nlabel = []\n', "ui.buttons.commands.tokens.label"),
    ('[ui.buttons.commands.disable]\nunknown = true\n', "ui.buttons.commands.disable"),
])
def test_project_ui_rejects_invalid_button_tables(
    tmp_path: Path, definition: str, expected_error: str,
):
    global_config = tmp_path / "global.toml"
    global_config.write_text("", encoding="utf-8")
    _project(tmp_path, definition)
    with pytest.raises(ValueError) as failure:
        load_config(global_config, workspace=tmp_path)
    assert expected_error in str(failure.value)


def test_project_ui_legacy_booleans_keep_no_custom_labels(tmp_path: Path):
    config = tmp_path / "global.toml"
    config.write_text("", encoding="utf-8")
    _project(
        tmp_path,
        "[ui.buttons]\nreset_history = false\n"
        "[ui.buttons.commands]\ntokens = false\n",
    )
    buttons = load_config(config, workspace=tmp_path).ui.buttons
    assert buttons.reset_history is False
    assert buttons.commands.tokens is False
    assert buttons.labels == {}
    assert buttons.commands.labels == {}


@pytest.mark.parametrize("value", ["true", "false"])
def test_system_prompt_override_is_project_only(tmp_path, value):
    global_config = tmp_path / "global.toml"
    global_config.write_text(f"[ui]\nallow_system_prompt_override = {value}\n")
    with pytest.raises(ValueError, match="only allowed in workspace project.toml"):
        load_config(global_config, workspace=tmp_path)


def test_system_prompt_override_defaults_off_and_project_enables(tmp_path):
    global_config = tmp_path / "global.toml"
    global_config.write_text("")
    assert load_config(global_config, workspace=tmp_path).ui.allow_system_prompt_override is False
    _project(tmp_path, "[ui]\nallow_system_prompt_override = true\n")
    assert load_config(global_config, workspace=tmp_path).ui.allow_system_prompt_override is True
    _project(tmp_path, '[ui]\nallow_system_prompt_override = "true"\n')
    with pytest.raises(ValueError, match="allow_system_prompt_override muss true oder false sein"):
        load_config(global_config, workspace=tmp_path)


def test_private_project_read_rejects_identity_change(tmp_path, monkeypatch):
    from cli_agent.settings import project_config

    folder = tmp_path / ".cli-agent"
    folder.mkdir()
    target = folder / "prompt.txt"
    target.write_text("original", encoding="utf-8")
    replacement = folder / "replacement.txt"
    replacement.write_text("different", encoding="utf-8")
    real_read = project_config.read_bounded_regular_file

    def swapped(root, relative, **kwargs):
        assert root == tmp_path.resolve()
        assert relative == ".cli-agent/prompt.txt"
        replacement.replace(target)
        return real_read(root, relative, **kwargs)

    monkeypatch.setattr(project_config, "read_bounded_regular_file", swapped)
    with pytest.raises(ValueError, match="replaced"):
        project_config.read_project_system_prompt(tmp_path, "prompt.txt")


def test_private_project_read_rejects_swapped_parent_symlink(tmp_path, monkeypatch):
    from cli_agent.settings import project_config

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    folder = workspace / ".cli-agent"
    folder.mkdir()
    (folder / "prompt.txt").write_text("ordinary", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "prompt.txt").write_text("outside-only", encoding="utf-8")
    probe = workspace / "probe"
    try:
        probe.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")
    probe.unlink()
    real_read = project_config.read_bounded_regular_file

    def swapped(root, relative, **kwargs):
        folder.rename(workspace / "original")
        folder.symlink_to(outside, target_is_directory=True)
        return real_read(root, relative, **kwargs)

    monkeypatch.setattr(project_config, "read_bounded_regular_file", swapped)
    with pytest.raises((OSError, ValueError)):
        project_config.read_project_system_prompt(workspace, "prompt.txt")


def test_project_tool_display_settings_override_user_and_merge_locales(tmp_path):
    user = tmp_path / "global.toml"
    user.write_text(
        '[ui.tools]\n'
        'agent__add_evidence = false\n'
        'os__read_file = "User reads"\n'
        'data__calculate = "User calculation"\n'
        'external__other = "Always inherited"\n'
        'final_result = true\n'
        '[ui.tools.external__search]\nde = "Suche"\nen = "Search"\n',
        encoding="utf-8",
    )
    _project(tmp_path,
        '[ui.tools]\n'
        'agent__add_evidence = true\n'
        'os__read_file = "Project reads"\n'
        'data__calculate = false\n'
        'final_result = false\n'
        '[ui.tools.external__search]\nde = "Recherche"\n'
        '[ui.tools.external__new]\nen = "New tool"\n',
    )
    config = load_config(user, workspace=tmp_path)
    assert config.ui.tools == {
        "agent__add_evidence": True,
        "os__read_file": "Project reads",
        "data__calculate": False,
        "external__other": "Always inherited",
        "final_result": False,
        "external__search": {"de": "Recherche", "en": "Search"},
        "external__new": {"en": "New tool"},
    }
    assert load_config(user).ui.tools["agent__add_evidence"] is False
    assert "vector__knowledge_search" not in config.ui.tools  # shipped default, not a config option


@pytest.mark.parametrize("definition", [
    '[ui]\ntools = false',
    '[ui.tools]\n"" = true',
    '[ui.tools]\n" name " = true',
    '[ui.tools]\nread = 1',
    '[ui.tools]\nread = ""',
    '[ui.tools]\nread = " padded "',
    '[ui.tools]\nread = "unsafe\\nlabel"',
    '[ui.tools]\nread = [' + '"x"' + ']',
    '[ui.tools]\nread = {}',
    '[ui.tools.read]\nunknown = "Label"',
    '[ui.tools.read]\nde = false',
    '[ui.tools.read]\nen = ""',
    '[ui.tools]\nread = "' + "x" * 121 + '"',
])
@pytest.mark.parametrize("project", [True, False])
def test_invalid_tool_display_settings_rejected(tmp_path, definition, project):
    user = tmp_path / "global.toml"
    user.write_text("" if project else definition, encoding="utf-8")
    if project:
        _project(tmp_path, definition)
    with pytest.raises(ValueError, match=r"ui\.tools"):
        load_config(user, workspace=tmp_path)


def test_role_settings_are_optional_and_resolve_private_prompt_files(tmp_path):
    from cli_agent.settings.project_config import agent_role_options

    config_file = tmp_path / "global.toml"
    config_file.write_text("", encoding="utf-8")
    assert agent_role_options(tmp_path, load_config(config_file).agent) == {}
    folder = _project(tmp_path, """
[agent]
system_prompt = "common.md"
[agent.main]
system_prompt = "main.md"
exclude_mcp = ["energy", "climate"]
[agent.sub_run]
system_prompt = "worker.md"
exclude_mcp = ["data"]
tool_description = "Read energy history."
""")
    for filename, body in (("common.md", "common"), ("main.md", "coordinator"),
                           ("worker.md", "worker")):
        (folder / filename).write_text(body, encoding="utf-8")
    config = load_config(config_file, workspace=tmp_path)
    assert config.agent.system_prompt == "common.md"
    assert agent_role_options(tmp_path, config.agent) == {
        "main_system_prompt": "coordinator",
        "sub_run_system_prompt": "worker",
        "main_exclude_mcp": ("energy", "climate"),
        "sub_run_exclude_mcp": ("data",),
        "sub_run_tool_description": "Read energy history.",
    }


@pytest.mark.parametrize("section,definition", [
    ("main", 'exclude_mcp = "os"'),
    ("sub_run", 'exclude_mcp = ["os", "os"]'),
    ("main", 'exclude_mcp = [42]'),
    ("sub_run", 'exclude_mcp = [" "]'),
    ("main", 'tool_description = "Not valid in Main"'),
    ("sub_run", 'tool_description = ""'),
    ("sub_run", 'unknown = true'),
])
def test_role_options_reject_malformed_configuration(tmp_path, section, definition):
    config_file = tmp_path / "global.toml"
    config_file.write_text("", encoding="utf-8")
    _project(tmp_path, f"[agent.{section}]\n{definition}\n")
    with pytest.raises(ValueError, match=f"agent.{section}"):
        load_config(config_file, workspace=tmp_path)


@pytest.mark.parametrize("role", ["main", "sub_run"])
def test_role_prompt_cannot_escape_private_project_directory(tmp_path, role):
    from cli_agent.settings.project_config import agent_role_options

    config_file = tmp_path / "global.toml"
    config_file.write_text("", encoding="utf-8")
    _project(tmp_path, f'[agent.{role}]\nsystem_prompt = "../secret.md"\n')
    config = load_config(config_file, workspace=tmp_path)
    with pytest.raises(ValueError, match="filename directly inside"):
        agent_role_options(tmp_path, config.agent)


def test_phase_output_modes_are_independent_and_merge(tmp_path):
    from cli_agent.settings.project_config import agent_role_options

    config_file = tmp_path / "global.toml"
    config_file.write_text("""
[agent.planning]
output_mode = "native"
[agent.knowledge]
output_mode = "prompted"
[agent.sub_run]
output_mode = "native"
""", encoding="utf-8")
    _project(tmp_path, """
[agent.planning]
output_mode = "prompted"
[agent.sub_run]
output_mode = "tool"
tool_description = "Read energy data"
""")
    config = load_config(config_file, workspace=tmp_path)
    assert config.agent.planning.output_mode == "prompted"
    assert config.agent.knowledge.output_mode == "prompted"
    assert config.agent.sub_run.output_mode == "tool"
    assert agent_role_options(tmp_path, config.agent) == {
        "planning_output_mode": "prompted",
        "knowledge_output_mode": "prompted",
        "sub_run_tool_description": "Read energy data",
    }


@pytest.mark.parametrize("section", ["planning", "knowledge", "sub_run"])
@pytest.mark.parametrize("value", ['"json"', "42", "true", '["tool"]'])
def test_invalid_phase_output_modes_are_rejected(tmp_path, section, value):
    path = tmp_path / "config.toml"
    path.write_text(f"[agent.{section}]\noutput_mode = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="output_mode"):
        load_config(path)


def test_evidence_compaction_project_overrides_and_runtime_options(tmp_path):
    from cli_agent.evidence.compaction import EvidenceCompactionConfig
    from cli_agent.settings.project_config import agent_role_options

    config_file = tmp_path / "global.toml"
    config_file.write_text("[agent.evidence_compaction]\nimmediate_threshold_bytes = 4096\n"
                           "visible_result_budget_bytes = 6000\nkeep_recent_tool_results = 5\n")
    _project(tmp_path, "[agent.evidence_compaction]\nvisible_result_budget_bytes = 18000\n")
    config = load_config(config_file, workspace=tmp_path)
    assert config.agent.evidence_compaction == EvidenceCompactionConfig(4096, 18000, 5)
    assert agent_role_options(tmp_path, config.agent)["evidence_compaction"] == config.agent.evidence_compaction
