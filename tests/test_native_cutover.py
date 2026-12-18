"""Tests for the engine cutover (Sub-PR 14)."""

from __future__ import annotations

import pytest

from cli_agent.native.cutover import EngineCutover, migration_notes


def test_productive_engine_is_native() -> None:
    cutover = EngineCutover()
    assert cutover.productive_engine == "pydantic-ai"
    assert cutover.version == "1.2.0"


def test_legacy_aliases_are_rejected() -> None:
    cutover = EngineCutover()
    assert cutover.is_legacy_alias("os__read_file") is True
    assert cutover.is_legacy_alias("agent__start_sub_run") is True
    assert cutover.is_legacy_alias("read_file") is False


def test_assert_productive_accepts_native_names() -> None:
    cutover = EngineCutover()
    # Must not raise.
    cutover.assert_productive(["read_file", "write_file", "list_directory"])


def test_assert_productive_rejects_legacy_aliases() -> None:
    cutover = EngineCutover()
    with pytest.raises(ValueError, match="rejected tool names"):
        cutover.assert_productive(["os__read_file"])


def test_native_components_are_listed() -> None:
    cutover = EngineCutover()
    components = cutover.native_components()
    for required in (
        "AgentFactory",
        "NativeMainAgent",
        "create_policy_aware_toolset",
        "NativePlanningPhase",
        "NativeKnowledgeAgent",
        "NativeSkills",
        "SandboxPolicy",
        "NativeSubAgents",
        "InterfaceParity",
    ):
        assert required in components


def test_migration_notes_mention_breaking_change() -> None:
    notes = migration_notes()
    assert "native tool names" in notes
    assert "os__" in notes
    assert "unchanged" in notes
