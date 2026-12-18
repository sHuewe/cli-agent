"""Tests for native SubAgents with bounded delegation (Sub-PR 12)."""

from __future__ import annotations

import pytest

from cli_agent.native.subagents import (
    DelegationBudget,
    EvidenceHandoff,
    NativeSubAgents,
    SubAgentSpec,
)


def test_spec_rejects_recursive_delegation() -> None:
    with pytest.raises(ValueError, match="must not be allowed to delegate"):
        SubAgentSpec(name="child", can_delegate=True)


def test_delegate_uses_only_child_tools_and_skills() -> None:
    spec = SubAgentSpec(
        name="researcher",
        tools=("read_file",),
        skills=("okf",),
        max_turns=2,
    )
    registry = NativeSubAgents([spec], budget=DelegationBudget(max_total_turns=4))
    result = registry.delegate(
        "researcher",
        "find the architecture doc",
        evidence=EvidenceHandoff(source_refs=("src-1",)),
    )
    assert result["tools"] == ["read_file"]
    assert result["skills"] == ["okf"]
    assert result["evidence"] == ["src-1"]
    assert result["budget_used"] == 1


def test_unknown_child_is_rejected() -> None:
    registry = NativeSubAgents([])
    with pytest.raises(ValueError, match="Unknown sub-agent"):
        registry.delegate("missing", "task")


def test_shared_budget_is_enforced() -> None:
    spec = SubAgentSpec(name="child", tools=())
    registry = NativeSubAgents([spec], budget=DelegationBudget(max_total_turns=1))
    registry.delegate("child", "first")
    with pytest.raises(RuntimeError, match="budget exceeded"):
        registry.delegate("child", "second")


def test_a2a_only_to_approved_peers() -> None:
    registry = NativeSubAgents([], approved_a2a_peers=("peer-a",))
    result = registry.a2a_delegate("peer-a", "task")
    assert result["peer"] == "peer-a"
    with pytest.raises(ValueError, match="not in the approved list"):
        registry.a2a_delegate("peer-b", "task")


def test_duplicate_names_are_rejected() -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        NativeSubAgents([
            SubAgentSpec(name="child"),
            SubAgentSpec(name="child"),
        ])


def test_evidence_handoff_is_identifiers_only() -> None:
    handoff = EvidenceHandoff(source_refs=("src-1", "IMG-abc"))
    # No payloads, only identifiers.
    assert all(isinstance(ref, str) for ref in handoff.source_refs)
    assert not hasattr(handoff, "payloads")
