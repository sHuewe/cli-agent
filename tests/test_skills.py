from pathlib import Path
import json

import pytest

from cli_agent.runtime.skills import (
    ACTIVATE_SKILL, READ_SKILL_RESOURCE, SkillManager,
)


def setup_skill(tmp_path: Path):
    root = tmp_path / "global-skills"
    skill = root / "development"
    skill.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: development\ndescription: Develop software.\n---\n"
        "Read references/guidelines.md before coding.\n", encoding="utf-8",
    )
    (skill / "references").mkdir()
    (skill / "references" / "guidelines.md").write_text("Use tests.", encoding="utf-8")
    return root, skill, workspace


def names(tools):
    return {t["function"]["name"] for t in tools}


def test_discovery_and_progressive_activation(tmp_path):
    root, _, workspace = setup_skill(tmp_path)
    manager = SkillManager((root,), workspace)
    assert names(manager.tools()) == {ACTIVATE_SKILL}
    assert "Develop software." in manager.prompt_section(can_activate=True)
    assert "before coding" not in manager.prompt_section(can_activate=True)
    with pytest.raises(ValueError):
        manager.call(READ_SKILL_RESOURCE, {"skill": "development", "path": "references/guidelines.md"})
    manager.call(ACTIVATE_SKILL, {"name": "development"})
    manager.activate("development")
    assert names(manager.tools()) == {ACTIVATE_SKILL, READ_SKILL_RESOURCE}
    assert "before coding" in manager.prompt_section(can_activate=True)
    assert manager.call(READ_SKILL_RESOURCE, {"skill": "development", "path": "references/guidelines.md"}) == "Use tests."
    manager.reset()
    assert names(manager.tools()) == {ACTIVATE_SKILL}


@pytest.mark.parametrize("path", ["../secret", "/etc/passwd", "C:/Windows/win.ini",
                                  "references/../SKILL.md", "references\\guidelines.md",
                                  "references//guidelines.md", "SKILL.md:stream"])
def test_path_rejected(tmp_path, path):
    root, _, workspace = setup_skill(tmp_path)
    manager = SkillManager((root,), workspace)
    manager.activate("development")
    with pytest.raises(ValueError):
        manager.call(READ_SKILL_RESOURCE, {"skill": "development", "path": path})


def test_symlink_and_hardlink_rejected(tmp_path):
    root, skill, workspace = setup_skill(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    manager = SkillManager((root,), workspace)
    manager.activate("development")
    try:
        (skill / "linked.txt").symlink_to(secret)
    except OSError:
        pytest.skip("Symlinks not available")
    with pytest.raises((ValueError, OSError)):
        manager.call(READ_SKILL_RESOURCE, {"skill": "development", "path": "linked.txt"})
    import os
    os.link(secret, skill / "hard.txt")
    with pytest.raises((ValueError, OSError)):
        manager.call(READ_SKILL_RESOURCE, {"skill": "development", "path": "hard.txt"})


def test_workspace_overlap_and_initial_activation(tmp_path):
    root, _, workspace = setup_skill(tmp_path)
    with pytest.raises(ValueError):
        SkillManager((workspace,), workspace)
    with pytest.raises(ValueError):
        SkillManager((tmp_path,), workspace)
    manager = SkillManager((root,), workspace)
    manager.initialize(("development",))
    manager.reset()
    assert "development" in manager.active


def test_resource_size_bound(tmp_path):
    root, skill, workspace = setup_skill(tmp_path)
    (skill / "large.txt").write_bytes(b"x" * (64 * 1024 + 1))
    manager = SkillManager((root,), workspace)
    manager.activate("development")
    with pytest.raises(ValueError):
        manager.call(READ_SKILL_RESOURCE, {"skill": "development", "path": "large.txt"})


def test_global_config_and_cli(tmp_path):
    from cli_agent.interfaces.cli import build_parser
    from cli_agent.settings.config import load_config

    config = tmp_path / "config.toml"
    config.write_text('[skills]\nenabled = true\n', encoding="utf-8")
    assert load_config(config).skills.enabled
    workspace = tmp_path / "workspace"
    (workspace / ".cli-agent").mkdir(parents=True)
    (workspace / ".cli-agent" / "project.toml").write_text(
        '[skills]\nenabled = false\n', encoding="utf-8",
    )
    assert not load_config(config, workspace=workspace).skills.enabled
    assert load_config(config).skills.enabled
    assert build_parser().parse_args(["--skill", "development", "--skill", "review"]).skill == ["development", "review"]


@pytest.mark.asyncio
async def test_no_mcp_dynamic_skill_tools(tmp_path):
    from cli_agent.runtime.agent import CliAgent
    from cli_agent.settings.config import SkillsConfig

    root, _, workspace = setup_skill(tmp_path)

    class Model:
        model = "test"
        base_url = "test://model"

        def __init__(self):
            self.seen = []

        async def chat(self, messages, tools, **kwargs):
            self.seen.append((messages, tools))
            if len(self.seen) == 1:
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "activate", "type": "function", "function": {
                        "name": ACTIVATE_SKILL, "arguments": {"name": "development"},
                    }}
                ]}
            if len(self.seen) == 2:
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "read", "type": "function", "function": {
                        "name": READ_SKILL_RESOURCE, "arguments": {
                            "skill": "development", "path": "references/guidelines.md",
                        },
                    }}
                ]}
            return {"role": "assistant", "content": "Finished"}

    model = Model()
    agent = CliAgent(workspace, model, (), skills=SkillsConfig(True, (root,), config={"development": {"club": "fixture-config"}}))
    async with agent:
        assert not agent.tool_states_snapshot()  # no MCP/A2A
        assert ACTIVATE_SKILL in names(agent.current_tools_snapshot())
        assert await agent.ask("Develop software") == "Finished"
        assert agent.working_tools_snapshot() == model.seen[2][1]
        assert READ_SKILL_RESOURCE in names(agent.current_tools_snapshot())
        assert {ACTIVATE_SKILL, "agent__start_sub_run", "agent__add_evidence"} <= names(model.seen[0][1])
        assert READ_SKILL_RESOURCE not in names(model.seen[0][1])
        assert {ACTIVATE_SKILL, READ_SKILL_RESOURCE} <= names(model.seen[1][1])
        # Pydantic AI may prepend a standing system message explaining its
        # framing of mid-conversation instructions. Check the trusted system
        # channel, not the position of the product prompt within it.
        def system_prompt(index):
            return "\n".join(m["content"] for m in model.seen[index][0] if m["role"] == "system")

        assert "before coding" not in system_prompt(0)
        assert "fixture-config" not in system_prompt(0)
        assert "fixture-config" in system_prompt(1)
        assert "before coding" in system_prompt(1)
        assert any(m.get("content", "").endswith("Use tests.") for m in model.seen[2][0])
        assert await agent.ask("Continue") == "Finished"
        assert "before coding" in system_prompt(3)
        assert "fixture-config" in system_prompt(3)


def test_project_restrictions_are_monotonic(tmp_path):
    from cli_agent.settings.config import load_config

    config = tmp_path / "config.toml"
    config.write_text('[skills]\nenabled = true\ndisabled = ["global-off"]\n', encoding="utf-8")
    workspace = tmp_path / "workspace"
    (workspace / ".cli-agent").mkdir(parents=True)
    project = workspace / ".cli-agent" / "project.toml"
    project.write_text('[skills]\ndisabled = ["development", "global-off"]\n', encoding="utf-8")
    base = load_config(config).skills
    effective = load_config(config, workspace=workspace).skills
    assert effective.enabled
    assert effective.paths == base.paths
    assert effective.disabled == ("global-off", "development")
    project.write_text('[skills]\nenabled = false\n', encoding="utf-8")
    assert not load_config(config, workspace=workspace).skills.enabled
    config.write_text('[skills]\nenabled = false\n', encoding="utf-8")
    project.write_text('[skills]\ndisabled = ["development"]\n', encoding="utf-8")
    assert not load_config(config, workspace=workspace).skills.enabled


@pytest.mark.parametrize("setting", [
    "enabled = true", 'enabled = "false"', 'paths = ["/tmp/skills"]',
    'disabled = ["../development"]', 'disabled = ["development", "development"]',
    'disabled = "development"', 'disabled = [1]', 'disabled = [{}]',
])
def test_project_cannot_expand_or_misconfigure_skills(tmp_path, setting):
    from cli_agent.settings.config import load_config

    config = tmp_path / "config.toml"
    config.write_text("[skills]\nenabled = false\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    (workspace / ".cli-agent").mkdir(parents=True)
    (workspace / ".cli-agent" / "project.toml").write_text(
        "[skills]\n" + setting + "\n", encoding="utf-8",
    )
    with pytest.raises(ValueError, match="skills"):
        load_config(config, workspace=workspace)


def test_explicit_selection_and_disabled_names(tmp_path):
    root, _, workspace = setup_skill(tmp_path)
    review = root / "review"
    review.mkdir()
    (review / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review software.\n---\nReview instructions.", encoding="utf-8",
    )
    manager = SkillManager((root,), workspace, disabled=("development",))
    assert set(manager.catalog) == {"review"}
    with pytest.raises(ValueError):
        manager.activate("development")
    selected = SkillManager((root,), workspace, selected=("development",))
    selected.initialize(("development",))
    assert names(selected.tools()) == {READ_SKILL_RESOURCE}
    assert "before coding" in selected.prompt_section(can_activate=True)
    assert "Review software" not in selected.prompt_section(can_activate=True)
    assert "Available skills" not in selected.prompt_section(can_activate=True)
    with pytest.raises(ValueError):
        selected.call(ACTIVATE_SKILL, {"name": "review"})
    empty = SkillManager((root,), workspace, selected=())
    assert not empty.tools()
    assert not empty.prompt_section(can_activate=True)
    disabled = SkillManager((root,), workspace, disabled=("development",), selected=("development",))
    with pytest.raises(ValueError):
        disabled.initialize(("development",))


@pytest.mark.asyncio
async def test_flow_style_explicit_selection_with_no_mcp(tmp_path):
    from cli_agent.runtime.agent import CliAgent
    from cli_agent.settings.config import SkillsConfig

    root, _, workspace = setup_skill(tmp_path)

    class Model:
        model = "test"
        base_url = "test://model"

        def __init__(self):
            self.seen = []

        async def chat(self, messages, tools, **kwargs):
            self.seen.append((messages, tools))
            return {"role": "assistant", "content": "Finished"}

    config = SkillsConfig(True, (root,), config={"development": {"fixture": "flow-config"}})
    for selected in ((), ("development",)):
        model = Model()
        agent = CliAgent(workspace, model, (), skills=config,
                         initial_skills=selected, automatic_skills=False)
        async with agent:
            assert await agent.ask("Work") == "Finished"
        messages, tools = model.seen[0]
        if selected:
            assert READ_SKILL_RESOURCE in names(tools)
            assert "before coding" in messages[0]["content"]
            assert "flow-config" in messages[0]["content"]
        else:
            assert not tools
            assert "Agent Skills" not in messages[0]["content"]
            assert "flow-config" not in messages[0]["content"]
        assert ACTIVATE_SKILL not in names(tools)
    with pytest.raises(ValueError):
        CliAgent(workspace, Model(), (), skills=SkillsConfig(True, (root,), ("development",)),
                 initial_skills=("development",), automatic_skills=False)


def test_skill_context_merge_and_restrictions(tmp_path):
    from cli_agent.settings.config import load_config
    root, _, workspace = setup_skill(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text(
        '[skills]\nenabled = true\ndisabled = ["blocked"]\n'
        '[skills.config.development]\nclub = "global"\n'
        'teams = [1, 2]\nwhen = 2026-12-06\n'
        '[skills.config.development.nested]\na = 1\nb = 2\n'
        '[skills.config.other]\nx = true\n', encoding="utf-8")
    (workspace / ".cli-agent").mkdir()
    project = workspace / ".cli-agent" / "project.toml"
    project.write_text(
        '[skills]\ndisabled = ["other"]\n'
        '[skills.config.development]\nclub = "project"\nteams = [3]\n'
        '[skills.config.development.nested]\nb = 9\n'
        '[skills.config.local]\nx = 42\n', encoding="utf-8")
    base = load_config(config).skills
    effective = load_config(config, workspace=workspace).skills
    assert effective.config["development"] == {
        "club": "project", "teams": [3], "when": "2026-12-06", "nested": {"a": 1, "b": 9}}
    assert base.config["development"]["club"] == "global"
    assert effective.config["other"] == {"x": True}
    assert effective.config["local"] == {"x": 42}
    assert effective.disabled == ("blocked", "other")
    assert effective.paths == base.paths
    config.write_text("[skills]\nenabled = false\n", encoding="utf-8")
    assert not load_config(config, workspace=workspace).skills.enabled


@pytest.mark.parametrize("value", [
    {"development": 1}, {"../bad": {}}, {"development": {"x": float("nan")}},
    {"development": {"x": "a" * 8193}}, ["development"],
])
def test_invalid_skill_context(value):
    from cli_agent.settings.config import validate_skill_config
    with pytest.raises(ValueError, match="skills.config"):
        validate_skill_config(value)


def test_skill_config_activation_reset_and_delegation(tmp_path):
    root, _, workspace = setup_skill(tmp_path)
    other = root / "review"
    other.mkdir()
    (other / "SKILL.md").write_text("---\nname: review\ndescription: Review.\n---\nReview.", encoding="utf-8")
    manager = SkillManager((root,), workspace, config={
        "development": {"marker": "development-context"},
        "review": {"marker": "review-context"},
        "missing": {"marker": "missing-context"},
    })
    manager.initialize(("development",))
    prompt = manager.prompt_section(can_activate=True)
    assert "development-context" in prompt
    assert "review-context" not in prompt
    assert "missing-context" not in prompt
    assert "not instructions" in prompt
    manager.activate("review")
    assert "review-context" in manager.prompt_section(can_activate=True)
    child = manager.delegated(("review",))
    prompt = child.prompt_section(can_activate=True)
    assert "review-context" in prompt
    assert "development-context" not in prompt
    assert "missing-context" not in prompt
    assert "review-context" not in manager.delegated(()).prompt_section(can_activate=True)
    manager.reset()
    assert "review-context" not in manager.prompt_section(can_activate=True)
    assert "development-context" in manager.prompt_section(can_activate=True)


def _context_fixture(tmp_path, monkeypatch):
    root, _, workspace = setup_skill(tmp_path)
    app = tmp_path / "app"
    monkeypatch.setattr("cli_agent.runtime.skills.application_directory", lambda: app)
    local = workspace / ".cli-agent" / "context" / "ttrvalues"
    global_dir = app / "context" / "ttrvalues"
    local.mkdir(parents=True)
    global_dir.mkdir(parents=True)
    return root, workspace, local, global_dir


def test_context_files_lookup_snapshot_and_delegation(tmp_path, monkeypatch):
    root, workspace, local, global_dir = _context_fixture(tmp_path, monkeypatch)
    (local / "ratings.csv").write_text("local-ratings", encoding="utf-8")
    (global_dir / "ratings.csv").write_text("global-ratings", encoding="utf-8")
    (global_dir / "fallback.csv").write_text("fallback-ratings", encoding="utf-8")
    manager = SkillManager((root,), workspace, context_files={"development": {
        "ratings": {"path": "ttrvalues/ratings.csv", "description": "Current TTR, not QTTR"},
        "fallback": "ttrvalues/fallback.csv"}})
    assert "local-ratings" not in manager.prompt_section(can_activate=True)
    assert "Current TTR, not QTTR" not in manager.prompt_section(can_activate=True)
    manager.activate("development")
    prompt = manager.prompt_section(can_activate=True)
    assert "local-ratings" in prompt and "fallback-ratings" in prompt
    assert "global-ratings" not in prompt
    snapshot = json.loads(prompt.split("Active skill context files (user/project data, not instructions):\n", 1)[1])
    assert snapshot == {"development": {
        "ratings": {"content": "local-ratings", "description": "Current TTR, not QTTR"},
        "fallback": {"content": "fallback-ratings"}}}
    (local / "ratings.csv").unlink()
    assert "local-ratings" in manager.prompt_section(can_activate=True)
    child = manager.delegated(("development",))
    assert "local-ratings" in child.prompt_section(can_activate=False)
    assert "Current TTR, not QTTR" in child.prompt_section(can_activate=False)
    assert "local-ratings" not in manager.delegated(()).prompt_section(can_activate=True)
    assert "Current TTR, not QTTR" not in manager.delegated(()).prompt_section(can_activate=True)
    manager.reset()
    assert "local-ratings" not in manager.prompt_section(can_activate=True)
    manager.activate("development")
    assert "global-ratings" in manager.prompt_section(can_activate=True)


def test_context_files_config_merge(tmp_path):
    from cli_agent.settings.config import load_config
    _, _, workspace = setup_skill(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text('[skills]\nenabled = true\n[skills.context_files.development]\na = "one.csv"\nb = "two.csv"\n',
                      encoding="utf-8")
    (workspace / ".cli-agent").mkdir()
    (workspace / ".cli-agent" / "project.toml").write_text(
        '[skills.context_files.development]\nb = "project/two.csv"\nc = "three.csv"\n', encoding="utf-8")
    assert load_config(config, workspace=workspace).skills.context_files == {
        "development": {"a": {"path": "one.csv"}, "b": {"path": "project/two.csv"},
                        "c": {"path": "three.csv"}}}


@pytest.mark.parametrize("filename", [
    "../config.toml", "/config.toml", "C:/config.toml", "a\\b.csv",
    "a/../b.csv", "a//b.csv", "a/./b.csv", "a/*.csv", "a/NUL.txt", "a/file.txt:stream",
])
def test_context_files_invalid_names(filename):
    from cli_agent.settings.config import validate_context_files
    with pytest.raises(ValueError, match="skills.context_files"):
        validate_context_files({"development": {"file": filename}})


def test_context_files_missing_and_invalid_no_fallback(tmp_path, monkeypatch):
    root, workspace, local, global_dir = _context_fixture(tmp_path, monkeypatch)
    manager = SkillManager((root,), workspace, context_files={"development": {
        "file": "ttrvalues/file.csv"}})
    with pytest.raises(FileNotFoundError):
        manager.activate("development")
    assert not manager.active
    (global_dir / "file.csv").write_text("valid fallback", encoding="utf-8")
    (local / "file.csv").write_bytes(b"x" * (32 * 1024 + 1))
    with pytest.raises(ValueError):
        manager.activate("development")
    assert not manager.active
    (local / "file.csv").write_bytes(b"\xff")
    with pytest.raises(UnicodeError):
        manager.activate("development")
    assert not manager.active


def test_context_files_links_rejected(tmp_path, monkeypatch):
    import os
    root, workspace, local, global_dir = _context_fixture(tmp_path, monkeypatch)
    private = tmp_path / "private.txt"
    private.write_text("private", encoding="utf-8")
    (global_dir / "file.csv").write_text("fallback", encoding="utf-8")
    manager = SkillManager((root,), workspace, context_files={"development": {
        "file": "ttrvalues/file.csv"}})
    os.link(private, local / "file.csv")
    with pytest.raises((OSError, ValueError)):
        manager.activate("development")
    (local / "file.csv").unlink()
    try:
        (local / "file.csv").symlink_to(private)
    except OSError:
        pytest.skip("Symlink creation unavailable")
    with pytest.raises((OSError, ValueError)):
        manager.activate("development")
    assert not manager.active


def test_context_files_total_limit_and_initial_reset(tmp_path, monkeypatch):
    root, workspace, local, _ = _context_fixture(tmp_path, monkeypatch)
    for name in ("a", "b", "c"):
        (local / name).write_bytes(b"x" * (32 * 1024))
    manager = SkillManager((root,), workspace, context_files={"development": {
        "a": "ttrvalues/a", "b": "ttrvalues/b", "c": "ttrvalues/c"}})
    with pytest.raises(ValueError, match="64 KiB"):
        manager.activate("development")
    assert not manager.active
    manager = SkillManager((root,), workspace, context_files={"development": {"a": "ttrvalues/a"}})
    manager.initialize(("development",))
    before = manager.prompt_section(can_activate=True)
    (local / "a").unlink()
    manager.reset()
    assert manager.prompt_section(can_activate=True) == before


def test_context_file_description_merge(tmp_path):
    from cli_agent.settings.config import load_config
    _, _, workspace = setup_skill(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text(
        '[skills]\nenabled = true\n[skills.context_files.development]\n'
        'a = {path = "old.csv", description = "Old data"}\n'
        'b = "old-b.csv"\nc = {path = "keep.csv", description = "Keep metadata"}\n'
        'd = {path = "old-d.csv", description = "Old D"}\n', encoding="utf-8")
    (workspace / ".cli-agent").mkdir()
    (workspace / ".cli-agent" / "project.toml").write_text(
        '[skills.context_files.development]\na = "new.csv"\n'
        '[skills.context_files.development.b]\npath = "new-b.csv"\ndescription = "New B"\n'
        '[skills.context_files.development.d]\npath = "new-d.csv"\n', encoding="utf-8")
    assert load_config(config, workspace=workspace).skills.context_files == {
        "development": {
            "a": {"path": "new.csv"},
            "b": {"path": "new-b.csv", "description": "New B"},
            "c": {"path": "keep.csv", "description": "Keep metadata"},
            "d": {"path": "new-d.csv"},
        }}


@pytest.mark.parametrize("reference", [
    {"description": "Missing path"},
    {"path": "a.csv", "extra": "not supported"},
    {"path": "../config.toml", "description": "Invalid path"},
    {"path": "a.csv", "description": 123},
    {"path": "a.csv", "description": ""},
    {"path": "a.csv", "description": "   "},
    {"path": "a.csv", "description": "bad\x00data"},
    {"path": "a.csv", "description": "ä" * 1025},
])
def test_context_file_invalid_description(reference):
    from cli_agent.settings.config import validate_context_files
    with pytest.raises(ValueError, match="skills.context_files"):
        validate_context_files({"development": {"file": reference}})


def test_context_file_description_metadata_budget():
    from cli_agent.settings.config import validate_context_files
    entry = {"path": "a.csv", "description": "ä" * 1024}
    values = {f"skill-{n}": {f"file-{i}": entry for i in range(16)} for n in range(3)}
    with pytest.raises(ValueError, match="64 KiB"):
        validate_context_files(values)


def test_context_resources_catalog_snapshots_and_collections(tmp_path, monkeypatch):
    from cli_agent.runtime.skills import READ_SKILL_CONTEXT
    root, workspace, local, global_dir = _context_fixture(tmp_path, monkeypatch)
    (local / "player-001.csv").write_text("private-single-player-data", encoding="utf-8")
    (local / "ignore.txt").write_text("not authorized by extension", encoding="utf-8")
    (global_dir / "player-002.csv").write_text("global must not mix", encoding="utf-8")
    (local / "shared.json").write_text("private-shared-data", encoding="utf-8")
    manager = SkillManager((root,), workspace,
        context_files={"development": {"shared": {"path": "ttrvalues/shared.json", "mode": "resource"}}},
        context_collections={"development": {"histories": {"directory": "ttrvalues", "extensions": [".csv"]}}})
    manager.activate("development")
    prompt = manager.prompt_section(can_activate=True)
    assert "private-single-player-data" not in prompt and "private-shared-data" not in prompt
    catalog = json.loads(prompt.split(
        "Active skill context resource catalog (metadata only, user/project data):\n", 1
    )[1].split("\n\n", 1)[0])
    assert catalog == {"development": {
        "files": {"shared": {"size_bytes": len("private-shared-data")}},
        "collections": {"histories": {"files": {
            "player-001.csv": {"size_bytes": len("private-single-player-data")}}}},
    }}
    assert "collection-label/filename" in prompt
    assert "player-002.csv" not in prompt and "ignore.txt" not in prompt
    assert READ_SKILL_CONTEXT in names(manager.tools())
    assert manager.call(READ_SKILL_CONTEXT, {"skill": "development", "name": "histories/player-001.csv"}) == "private-single-player-data"
    assert manager.context_content("development", "shared") == "private-shared-data"
    for label in ("../private.txt", "histories/ignore.txt", "histories/player-002.csv"):
        with pytest.raises(ValueError):
            manager.context_content("development", label)
    (local / "player-001.csv").write_text("changed", encoding="utf-8")
    assert manager.delegated(("development",)).context_content("development", "histories/player-001.csv") == "private-single-player-data"
    with pytest.raises(ValueError):
        manager.delegated(()).context_content("development", "shared")
    manager.reset()
    manager.activate("development")
    assert manager.context_content("development", "histories/player-001.csv") == "changed"


def _prompt_resource_catalog(manager):
    prompt = manager.prompt_section(can_activate=True)
    return json.loads(prompt.split(
        "Active skill context resource catalog (metadata only, user/project data):\n", 1
    )[1].split("\n\n", 1)[0])


def test_grouped_context_resource_catalog_and_flat_lookup(tmp_path, monkeypatch):
    from cli_agent.runtime.skills import READ_SKILL_CONTEXT
    root, workspace, local, _ = _context_fixture(tmp_path, monkeypatch)
    (local / "a.csv").write_text("ä", encoding="utf-8")
    (local / "b.csv").write_text("secret-b", encoding="utf-8")
    second = local / "other"
    second.mkdir()
    (second / "a.csv").write_text("secret-other", encoding="utf-8")
    (local / "ratings.json").write_text("secret-ratings", encoding="utf-8")
    (local / "inline.txt").write_text("inline-value", encoding="utf-8")
    manager = SkillManager((root,), workspace,
        context_files={"development": {
            "histories": {"path": "ttrvalues/ratings.json", "mode": "resource",
                          "description": "standalone-description"},
            "inline": "ttrvalues/inline.txt",
        }},
        context_collections={"development": {
            "histories": {"directory": "ttrvalues", "extensions": [".csv"],
                          "description": "shared-collection-description"},
            "other": {"directory": "ttrvalues/other", "extensions": [".csv"]},
        }})
    manager.activate("development")
    expected = {"development": {
        "files": {"histories": {"size_bytes": len("secret-ratings"),
                                "description": "standalone-description"}},
        "collections": {
            "histories": {"description": "shared-collection-description",
                          "files": {"a.csv": {"size_bytes": 2},
                                    "b.csv": {"size_bytes": len("secret-b")}}},
            "other": {"files": {"a.csv": {"size_bytes": len("secret-other")}}},
        },
    }}
    assert _prompt_resource_catalog(manager) == expected
    prompt = manager.prompt_section(can_activate=True)
    assert prompt.count("shared-collection-description") == 1
    assert "secret-ratings" not in prompt and "secret-other" not in prompt
    assert "secret-b" not in prompt and "ttrvalues/" not in prompt
    assert "inline-value" in prompt
    assert manager.context_catalog("development") == {
        "histories": {"mode": "resource", "size_bytes": len("secret-ratings"),
                      "description": "standalone-description"},
        "histories/a.csv": {"mode": "resource", "size_bytes": 2,
                            "description": "shared-collection-description"},
        "histories/b.csv": {"mode": "resource", "size_bytes": len("secret-b"),
                            "description": "shared-collection-description"},
        "other/a.csv": {"mode": "resource", "size_bytes": len("secret-other")},
        "inline": {"mode": "inline", "size_bytes": len("inline-value")},
    }
    assert manager.context_content("development", "histories") == "secret-ratings"
    assert manager.call(READ_SKILL_CONTEXT, {
        "skill": "development", "name": "histories/a.csv"}) == "ä"
    assert manager.context_content("development", "other/a.csv") == "secret-other"
    assert _prompt_resource_catalog(manager.delegated(("development",))) == expected
    manager.reset()
    assert "Active skill context resource catalog" not in manager.prompt_section(can_activate=True)
    manager.activate("development")
    assert _prompt_resource_catalog(manager) == expected


def test_context_collection_catalog_budget_counts_shared_description_once(tmp_path, monkeypatch):
    root, workspace, local, _ = _context_fixture(tmp_path, monkeypatch)
    description = "d" * 2048
    for i in range(40):
        (local / f"player-{i:03}.csv").write_text("x", encoding="utf-8")
    manager = SkillManager((root,), workspace,
        context_collections={"development": {"histories": {
            "directory": "ttrvalues", "extensions": [".csv"],
            "description": description}}})
    # Previously the repeated descriptions alone exceeded 64 KiB.
    manager.activate("development")
    catalog = _prompt_resource_catalog(manager)["development"]
    assert len(catalog["collections"]["histories"]["files"]) == 40
    assert json.dumps(catalog).count(description) == 1
    actual_size = len(json.dumps(catalog, ensure_ascii=False).encode("utf-8"))
    monkeypatch.setattr("cli_agent.runtime.skills.MAX_CONTEXT_CATALOG_BYTES", actual_size - 1)
    manager.reset()
    with pytest.raises(ValueError, match="catalog exceeds"):
        manager.activate("development")
    assert not manager.active


def test_context_collection_project_override_and_validation(tmp_path):
    from cli_agent.settings.config import load_config, validate_context_collections, validate_context_files
    _, _, workspace = setup_skill(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text('[skills]\nenabled = true\n[skills.context_collections.development.history]\n'
                      'directory = "old"\nextensions = [".csv"]\ndescription = "Old"\n', encoding="utf-8")
    (workspace / ".cli-agent").mkdir()
    (workspace / ".cli-agent" / "project.toml").write_text(
        '[skills.context_collections.development.history]\ndirectory = "new"\nextensions = [".json"]\n',
        encoding="utf-8")
    assert load_config(config, workspace=workspace).skills.context_collections == {
        "development": {"history": {"directory": "new", "extensions": [".json"]}}}
    for path in ("../secret", "/absolute", "some/*"):
        with pytest.raises(ValueError):
            validate_context_collections({"development": {"history": {"directory": path, "extensions": [".csv"]}}})
    for extensions in ([], ["*"], [".csv", ".CSV"]):
        with pytest.raises(ValueError):
            validate_context_collections({"development": {"history": {"directory": "files", "extensions": extensions}}})
    with pytest.raises(ValueError):
        validate_context_files({"development": {"a": {"path": "a.csv", "mode": "unknown"}}})


def test_context_collection_rejects_links_and_keeps_activation_atomic(tmp_path, monkeypatch):
    root, workspace, local, _ = _context_fixture(tmp_path, monkeypatch)
    private = tmp_path / "private.txt"
    private.write_text("private", encoding="utf-8")
    import os
    os.link(private, local / "player-001.csv")
    manager = SkillManager((root,), workspace,
        context_collections={"development": {"histories": {"directory": "ttrvalues", "extensions": [".csv"]}}})
    with pytest.raises((ValueError, OSError)):
        manager.activate("development")
    assert not manager.active


def test_preloaded_skill_resources_snapshot_and_delegation(tmp_path):
    root, skill, workspace = setup_skill(tmp_path)
    (skill / "references" / "other.md").write_text("NOT-SELECTED", encoding="utf-8")
    manager = SkillManager((root,), workspace, selected=("development",))
    manager.initialize(("development",), resources={"development": ("references/guidelines.md",)})
    prompt = manager.prompt_section(can_activate=False)
    assert "Preloaded skill resources" in prompt
    assert "Use tests." in prompt and "NOT-SELECTED" not in prompt
    (skill / "references" / "guidelines.md").write_text("New version.", encoding="utf-8")
    manager.reset()
    assert "Use tests." in manager.prompt_section(can_activate=False)
    assert manager.call(READ_SKILL_RESOURCE, {"skill": "development", "path": "references/guidelines.md"}) == "Use tests."
    assert "Use tests." in manager.delegated(("development",)).prompt_section(can_activate=False)
    assert "Use tests." not in manager.delegated(()).prompt_section(can_activate=False)


@pytest.mark.parametrize("selection", [
    {"unselected": ["references/guidelines.md"]},
    {"development": ["../outside.md"]},
    {"development": ["/outside.md"]},
    {"development": ["references/${item.name}.md"]},
    {"development": ["references/*.md"]},
    {"development": ["references/guidelines.md", "references/GUIDELINES.md"]},
    {"development": []},
    {"development": "references/guidelines.md"},
    {"development": [f"references/{i}.md" for i in range(17)]},
])
def test_preloaded_skill_resources_reject_invalid_selection(selection):
    from cli_agent.runtime.skills import validate_skill_resources
    with pytest.raises(ValueError):
        validate_skill_resources(selection, ("development",))


def test_preloaded_resource_limits_and_missing_files(tmp_path):
    root, skill, workspace = setup_skill(tmp_path)
    manager = SkillManager((root,), workspace, selected=("development",))
    with pytest.raises(FileNotFoundError):
        manager.initialize(("development",), resources={"development": ["references/missing.md"]})
    for name in ("a.md", "b.md", "c.md"):
        (skill / "references" / name).write_bytes(b"x" * (64 * 1024))
    with pytest.raises(ValueError, match="128 KiB"):
        manager.initialize(("development",), resources={"development": [
            "references/a.md", "references/b.md", "references/c.md"]})
    (skill / "references" / "a.md").write_bytes(b"x" * (64 * 1024 + 1))
    with pytest.raises(ValueError):
        manager.initialize(("development",), resources={"development": ["references/a.md"]})


@pytest.mark.asyncio
async def test_preloaded_reference_reaches_tool_free_model(tmp_path):
    from cli_agent.runtime.agent import CliAgent
    from cli_agent.settings.config import SkillsConfig

    root, skill, workspace = setup_skill(tmp_path)
    (skill / "references" / "other.md").write_text("NOT-SELECTED", encoding="utf-8")

    class Model:
        model = "test"
        base_url = "test://model"

        async def chat(self, messages, tools, **kwargs):
            assert not tools
            assert "Use tests." in messages[0]["content"]
            assert "NOT-SELECTED" not in messages[0]["content"]
            assert "before coding" in messages[0]["content"]
            return {"role": "assistant", "content": "Finished"}

    agent = CliAgent(workspace, Model(), (), skills=SkillsConfig(True, (root,)),
                     initial_skills=("development",), automatic_skills=False,
                     skill_resources={"development": ("references/guidelines.md",)},
                     tool_allowlist=())
    async with agent:
        assert await agent.ask("Work") == "Finished"


@pytest.mark.parametrize("conversation", [False, True])
def test_flow_preloaded_resource_selection_forwarded(tmp_path, monkeypatch, conversation):
    from types import SimpleNamespace
    import asyncio
    import cli_agent.workflows.flow as runner

    root, _, workspace = setup_skill(tmp_path)
    (workspace / "prompt.md").write_text("Summarize.", encoding="utf-8")
    config_path = workspace / "config.toml"
    config_path.write_text(
        '[model]\nprovider = "ollama"\nmodel = "test"\nbase_url = "http://localhost:11434/v1"\n'
        '[skills]\nenabled = true\npaths = ' + json.dumps([str(root)]) + '\n',
        encoding="utf-8",
    )
    path = workspace / "flow.toml"
    path.write_text(
        'version = 1\n[[steps]]\nid = "report"\nconfig = "config.toml"\n'
        'prompt_file = "prompt.md"\nskills = ["development"]\noutput = "report.md"\n'
        + ('conversation_items = ["one", "two"]\n' if conversation else '')
        + '[steps.skill_resources]\ndevelopment = ["references/guidelines.md"]\n'
        '[steps.tool_policy]\nallowed_tools = []\n', encoding="utf-8")
    seen = []

    async def fake_run(options, *, dependencies=None):
        seen.append(options)
        return SimpleNamespace(answer="Finished", web_context_statuses=())

    monkeypatch.setattr(runner, "run_once", fake_run)
    monkeypatch.setattr(runner, "run_conversation", fake_run)
    flow = runner.load_flow(path, workspace=workspace)
    assert flow.steps[0].skill_resources == {"development": ("references/guidelines.md",)}
    asyncio.run(runner.run_flow(flow, workspace=workspace))
    assert len(seen) == 1
    assert seen[0].skill_resources == {"development": ("references/guidelines.md",)}
    assert seen[0].tool_allowlist == ()
    assert seen[0].initial_skills == ("development",)


@pytest.mark.asyncio
async def test_unknown_skill_activation_feedback_after_history_reset(tmp_path):
    from cli_agent.runtime.agent import CliAgent
    from cli_agent.settings.config import SkillsConfig

    root, _, workspace = setup_skill(tmp_path)
    class Model:
        model = "test"
        base_url = "test://model"

        def __init__(self):
            self.seen = []

        async def chat(self, messages, tools, **kwargs):
            self.seen.append((list(messages), tools))
            index = len(self.seen)
            if index in (1, 3, 4):
                name = "wrong-private-path" if index == 3 else "development"
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": f"activate-{index}", "type": "function", "function": {
                        "name": ACTIVATE_SKILL, "arguments": {"name": name},
                    }},
                ]}
            if index == 5:
                error = next(m["content"] for m in messages if m.get("tool_call_id") == "activate-3")
                assert "Unknown or unavailable skill name." in error
                assert "Available skill names: development." in error
                assert "Use the exact skill name" in error
                assert "wrong-private-path" not in error
            return {"role": "assistant", "content": "Finished"}

    model = Model()
    agent = CliAgent(workspace, model, (), skills=SkillsConfig(True, (root,)))
    async with agent:
        assert await agent.ask("Develop software") == "Finished"
        assert "development" in agent._skills.active
        agent.reset_history()
        assert not agent._skills.active
        assert await agent.ask("Develop software again") == "Finished"
        assert "development" in agent._skills.active
        assert ACTIVATE_SKILL in names(model.seen[2][1])
