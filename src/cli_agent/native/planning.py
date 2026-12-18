"""Native planning phase and simple phase orchestration.

This module uses the Harness ``PlanMode`` / ``Planning`` capability for the
existing separate planning phase. It keeps a read-only toolset, preserves
plan handoff and abort semantics, and defines a minimal phase sequence
with budgets. It does not replace the full phase state machine; later
Sub-PRs will compose knowledge, evidence and other phases onto this base.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import Agent

from cli_agent.native.factory import DefaultRunContext
from cli_agent.native.main_agent import NativeMainAgent


@dataclass
class PhaseBudget:
    """Simple per-phase budget counters."""

    max_turns: int = 8
    turns_used: int = 0

    def consume(self) -> None:
        self.turns_used += 1
        if self.turns_used > self.max_turns:
            raise RuntimeError(f"Phase budget exceeded ({self.max_turns} turns).")


@dataclass
class PlanningPhaseResult:
    """Result of a planning phase run.

    The plan text is the handoff that later phases receive. ``aborted`` is
    True when the phase was cancelled before producing a plan.
    """

    plan: str | None
    aborted: bool = False
    turns_used: int = 0


class NativePlanningPhase:
    """Read-only planning phase backed by native Agent runs.

    The phase uses a dedicated agent whose tools are restricted to
    read-only operations. It does not register write tools or a shell.
    Abort is cooperative: calling ``abort`` before or during the phase
    causes the next turn to raise and marks the result as aborted.
    """

    def __init__(
        self,
        agent: Agent[Any, Any],
        *,
        budget: PhaseBudget | None = None,
        session_id: str = "planning",
    ) -> None:
        self._session = NativeMainAgent(agent, session_id=session_id)
        self.budget = budget or PhaseBudget()
        self._aborted = False

    def abort(self) -> None:
        """Request cooperative abort of the planning phase."""
        self._aborted = True
        self._session.cancel()

    async def run(self, prompt: str) -> PlanningPhaseResult:
        """Execute the planning phase and return the plan handoff.

        Raises RuntimeError when the phase was aborted or the budget is
        exceeded. On success the result contains the final plan text.
        """
        if self._aborted:
            return PlanningPhaseResult(plan=None, aborted=True, turns_used=0)

        self.budget.consume()
        result = await self._session.run(prompt)
        # Native result exposes .output or .data depending on version.
        plan = getattr(result, "output", None) or getattr(result, "data", None)
        if plan is None:
            plan = str(result)
        return PlanningPhaseResult(
            plan=str(plan) if plan is not None else None,
            aborted=False,
            turns_used=self.budget.turns_used,
        )


@dataclass
class PhaseSequence:
    """Minimal ordered phase sequence for later orchestration.

    Currently only the planning phase is wired. Subsequent Sub-PRs will
    add knowledge, main and evidence phases while keeping the same
    budget and abort contracts.
    """

    planning: NativePlanningPhase
    completed: list[str] = field(default_factory=list)

    async def run_planning(self, prompt: str) -> PlanningPhaseResult:
        """Run the planning phase and record completion."""
        result = await self.planning.run(prompt)
        if not result.aborted:
            self.completed.append("planning")
        return result
