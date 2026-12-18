"""Tests for the native planning phase (Sub-PR 07)."""

from __future__ import annotations

import pytest

from cli_agent.native.factory import AgentFactory, DefaultRunContext
from cli_agent.native.planning import (
    NativePlanningPhase,
    PhaseBudget,
    PhaseSequence,
)


@pytest.mark.asyncio
async def test_planning_phase_returns_plan() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(
        instructions="Produce a short plan.",
        output_type=str,
        deps_type=DefaultRunContext,
    )
    phase = NativePlanningPhase(agent, budget=PhaseBudget(max_turns=3))
    result = await phase.run("plan the work")
    assert result.aborted is False
    assert result.plan is not None
    assert result.turns_used == 1


@pytest.mark.asyncio
async def test_planning_phase_abort_before_run() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    phase = NativePlanningPhase(agent)
    phase.abort()
    result = await phase.run("should not run")
    assert result.aborted is True
    assert result.plan is None


@pytest.mark.asyncio
async def test_planning_budget_exceeded() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    phase = NativePlanningPhase(agent, budget=PhaseBudget(max_turns=1))
    await phase.run("first")
    with pytest.raises(RuntimeError, match="budget exceeded"):
        await phase.run("second")


@pytest.mark.asyncio
async def test_phase_sequence_records_completion() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    sequence = PhaseSequence(planning=NativePlanningPhase(agent))
    result = await sequence.run_planning("plan")
    assert result.aborted is False
    assert "planning" in sequence.completed


def test_planning_phase_rejects_write_tools() -> None:
    """Agents with write or shell tools must be rejected at construction."""
    def write_file(path: str, content: str) -> str:
        return "wrote"

    factory = AgentFactory(model="test")
    agent = factory.create(
        output_type=str,
        deps_type=DefaultRunContext,
        tools=[write_file],
    )
    with pytest.raises(ValueError, match="read-only agent"):
        NativePlanningPhase(agent)
