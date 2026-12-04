from pathlib import Path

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
    with pytest.raises(ValueError, match="global"):
        load_config(config, workspace=workspace)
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
    agent = CliAgent(workspace, model, (), skills=SkillsConfig(True, (root,)))
    async with agent:
        assert await agent.ask("Develop software") == "Finished"
        assert names(model.seen[0][1]) == {ACTIVATE_SKILL}
        assert names(model.seen[1][1]) == {ACTIVATE_SKILL, READ_SKILL_RESOURCE}
        assert "before coding" not in model.seen[0][0][0]["content"]
        assert "before coding" in model.seen[1][0][0]["content"]
        assert any(m.get("content") == "Use tests." for m in model.seen[2][0])
        assert await agent.ask("Continue") == "Finished"
        assert "before coding" in model.seen[3][0][0]["content"]
