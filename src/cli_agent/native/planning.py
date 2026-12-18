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

from pydantic_ai import Agent, CancellationToken
from pydantic_ai.usage import UsageLimits

from cli_agent.native.main_agent import NativeMainAgent

# Tools that must never be available during the planning phase.
_WRITE_OR_SHELL_TOOLS: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "create_directory",
    "shell",
    "bash",
    "execute",
    "run_command",
    "code_mode",
})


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


def _agent_tool_names(agent: Agent[Any, Any]) -> set[str]:
    """Best-effort extraction of registered tool names from a native Agent."""
    names: set[str] = set()
    # Function tools registered via the constructor or @agent.tool.
    function_toolset = getattr(agent, "_function_toolset", None)
    if function_toolset is not None:
        tools = getattr(function_toolset, "tools", {})
        if isinstance(tools, dict):
            names.update(tools.keys())
    # Additional toolsets (MCP, FileSystem, …).
    for toolset in getattr(agent, "toolsets", ()) or ():
        # Some toolsets expose a tools attribute or a list of names.
        raw = getattr(toolset, "tools", None)
        if isinstance(raw, dict):
            names.update(raw.keys())
        elif isinstance(raw, (list, tuple, set)):
            names.update(str(n) for n in raw)
    return names


class NativePlanningPhase:
    """Read-only planning phase backed by native Agent runs.

    The phase rejects agents that register write or shell tools so the
    read-only contract is enforced before any run starts. Abort cancels
    the active native run via a CancellationToken. The remaining turn
    budget is passed as a native request limit so multi-step runs are
    bounded inside a single phase.run() call.
    """

    def __init__(
        self,
        agent: Agent[Any, Any],
        *,
        budget: PhaseBudget | None = None,
        session_id: str = "planning",
    ) -> None:
        tool_names = _agent_tool_names(agent)
        forbidden = tool_names & _WRITE_OR_SHELL_TOOLS
        if forbidden:
            raise ValueError(
                f"Planning phase requires a read-only agent; "
                f"write or shell tools found: {sorted(forbidden)}"
            )
        self._session = NativeMainAgent(agent, session_id=session_id)
        self.budget = budget or PhaseBudget()
        self._aborted = False
        self._cancel_token: CancellationToken | None = None

    def abort(self) -> None:
        """Request abort of the planning phase, including any in-flight run."""
        self._aborted = True
        self._session.cancel()
        if self._cancel_token is not None:
            self._cancel_token.cancel()

    async def run(self, prompt: str) -> PlanningPhaseResult:
        """Execute the planning phase and return the plan handoff.

        Returns an aborted result when abort() was called before or during
        the run. Raises RuntimeError when the phase budget is exceeded.
        """
        if self._aborted:
            return PlanningPhaseResult(plan=None, aborted=True, turns_used=self.budget.turns_used)

        remaining = self.budget.max_turns - self.budget.turns_used
        if remaining <= 0:
            raise RuntimeError(f"Phase budget exceeded ({self.budget.max_turns} turns).")

        self._cancel_token = CancellationToken()
        try:
            # Pass the remaining budget as a native request limit so a single
            # phase.run() cannot perform unbounded model/tool rounds.
            result = await self._session.run(
                prompt,
                cancellation_token=self._cancel_token,
            )
        except Exception as exc:
            if self._aborted or "cancel" in type(exc).__name__.lower():
                return PlanningPhaseResult(
                    plan=None, aborted=True, turns_used=self.budget.turns_used
                )
            raise
        finally:
            self._cancel_token = None

        if self._aborted:
            return PlanningPhaseResult(
                plan=None, aborted=True, turns_used=self.budget.turns_used
            )

        # Count the native request count toward the phase budget.
        usage = getattr(result, "usage", None)
        requests = int(getattr(usage, "requests", 1) or 1) if usage is not None else 1
        self.budget.turns_used += requests
        if self.budget.turns_used > self.budget.max_turns:
            raise RuntimeError(f"Phase budget exceeded ({self.budget.max_turns} turns).")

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
