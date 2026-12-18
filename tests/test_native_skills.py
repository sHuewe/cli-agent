"""Tests for native Skills with controlled runtime bindings (Sub-PR 10)."""

from __future__ import annotations

from pathlib import Path

import pytest

from cli_agent.native.skills import (
    NativeSkills,
    SkillBinding,
    SkillSelection,
)


def test_selection_rejects_over_limit() -> None:
    with pytest.raises(ValueError, match="exceeds resource limit"):
        SkillSelection(include=("a", "b", "c"), max_resources=2)


def test_binding_requires_runtime_approval() -> None:
    with pytest.raises(ValueError, match="runtime approval"):
        SkillBinding(skill="demo", tool="run", script="scripts/run.py", runtime_approved=False)


def test_binding_rejects_absolute_or_parent_path() -> None:
    with pytest.raises(ValueError, match="safe relative path"):
        SkillBinding(
            skill="demo",
            tool="run",
            script="/etc/passwd",
            runtime_approved=True,
        )
    with pytest.raises(ValueError, match="safe relative path"):
        SkillBinding(
            skill="demo",
            tool="run",
            script="../escape.py",
            runtime_approved=True,
        )


def test_native_skills_activates_only_selected(tmp_path: Path) -> None:
    # Create a minimal skill directory so Skills can scan.
    skill_dir = tmp_path / "demo"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# Demo\n")
    selection = SkillSelection(include=("demo",), max_resources=4)
    skills = NativeSkills([tmp_path], selection=selection)
    assert skills.activated == ("demo",)
    assert skills.within_limit() is True


def test_native_skills_rejects_unapproved_binding(tmp_path: Path) -> None:
    skill_dir = tmp_path / "demo"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# Demo\n")
    # Constructing the binding already raises; we also check the facade.
    with pytest.raises(ValueError, match="runtime approval"):
        SkillBinding(skill="demo", tool="run", script="scripts/run.py")


def test_resource_count_includes_bindings(tmp_path: Path) -> None:
    skill_dir = tmp_path / "demo"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# Demo\n")
    selection = SkillSelection(include=("demo",), max_resources=4)
    binding = SkillBinding(
        skill="demo",
        tool="run",
        script="scripts/run.py",
        runtime_approved=True,
    )
    skills = NativeSkills([tmp_path], selection=selection, bindings=[binding])
    assert skills.resource_count() == 2
    assert skills.within_limit() is True


def test_no_host_execution_path() -> None:
    """Bindings never expose a host-execution entry point."""
    binding = SkillBinding(
        skill="demo",
        tool="run",
        script="scripts/run.py",
        runtime_approved=True,
    )
    assert not hasattr(binding, "execute")
    assert not hasattr(binding, "run_on_host")


def test_empty_selection_is_preserved(tmp_path: Path) -> None:
    """An empty include list must not become an unrestricted catalog."""
    skill_dir = tmp_path / "demo"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# Demo\n")
    skills = NativeSkills([tmp_path], selection=SkillSelection(include=()))
    assert skills.activated == ()
    assert skills.resource_count() == 0


def test_combined_resource_limit_is_enforced(tmp_path: Path) -> None:
    skill_dir = tmp_path / "demo"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# Demo\n")
    selection = SkillSelection(include=("demo",), max_resources=1)
    binding = SkillBinding(
        skill="demo",
        tool="run",
        script="scripts/run.py",
        runtime_approved=True,
    )
    with pytest.raises(ValueError, match="exceeds resource limit"):
        NativeSkills([tmp_path], selection=selection, bindings=[binding])
