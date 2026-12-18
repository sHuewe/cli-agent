"""Harness SubAgents with bounded delegation.

This module uses the Harness ``SubAgents`` capability for the existing
sub-run function. Child agents are created explicitly with restricted
toolsets, active skills, shared budgets and evidence handoff. Recursive
delegation and privilege inheritance that would give the child additional
rights are rejected. A2A delegation remains limited to approved external
peers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class SubAgentSpec:
    """Explicit specification for one child agent.

    The child receives only the listed tools and skills. It cannot
    inherit additional tools from the parent and cannot delegate further.
    """

    name: str
    tools: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    max_turns: int = 4
    can_delegate: bool = False

    def __post_init__(self) -> None:
        if self.can_delegate:
            raise ValueError(
                f"Sub-agent {self.name!r} must not be allowed to delegate; "
                "recursive delegation is forbidden."
            )
        if self.max_turns < 1:
            raise ValueError("max_turns must be at least 1.")


@dataclass
class DelegationBudget:
    """Shared budget across parent and children."""

    max_total_turns: int = 16
    used: int = 0

    def consume(self, turns: int) -> None:
        self.used += turns
        if self.used > self.max_total_turns:
            raise RuntimeError(
                f"Shared delegation budget exceeded ({self.max_total_turns})."
            )


@dataclass
class EvidenceHandoff:
    """Evidence identifiers passed from parent to child.

    Only identifiers are transferred; the child does not receive additional
    source privileges.
    """

    source_refs: tuple[str, ...] = ()


class NativeSubAgents:
    """Bounded sub-agent registry.

    Children are registered explicitly. The parent cannot grant a child
    tools or skills that are not in the child's own spec, and children
    cannot delegate further.
    """

    def __init__(
        self,
        specs: list[SubAgentSpec],
        *,
        budget: DelegationBudget | None = None,
        approved_a2a_peers: tuple[str, ...] = (),
    ) -> None:
        self._specs = {spec.name: spec for spec in specs}
        self.budget = budget or DelegationBudget()
        self.approved_a2a_peers = frozenset(approved_a2a_peers)
        # Reject duplicate names.
        if len(self._specs) != len(specs):
            raise ValueError("Duplicate sub-agent names are not allowed.")

    def delegate(
        self,
        name: str,
        task: str,
        *,
        evidence: EvidenceHandoff | None = None,
    ) -> dict[str, Any]:
        """Delegate a task to a registered child.

        The child runs with only its own tools and skills. The shared
        budget is consumed. Evidence is handed off by identifier only.
        """
        spec = self._specs.get(name)
        if spec is None:
            raise ValueError(f"Unknown sub-agent: {name!r}")
        if spec.can_delegate:
            raise ValueError("Recursive delegation is forbidden.")
        self.budget.consume(1)
        return {
            "agent": name,
            "task": task,
            "tools": list(spec.tools),
            "skills": list(spec.skills),
            "evidence": list(evidence.source_refs) if evidence else [],
            "budget_used": self.budget.used,
        }

    def a2a_delegate(self, peer: str, task: str) -> dict[str, Any]:
        """Delegate to an external A2A peer only if it is approved."""
        if peer not in self.approved_a2a_peers:
            raise ValueError(
                f"A2A peer {peer!r} is not in the approved list."
            )
        self.budget.consume(1)
        return {"peer": peer, "task": task, "budget_used": self.budget.used}
