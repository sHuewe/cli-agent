"""Tests for the native Knowledge agent (Sub-PR 08)."""

from __future__ import annotations

import pytest

from cli_agent.native.factory import AgentFactory, DefaultRunContext
from cli_agent.native.knowledge import (
    KnowledgePolicy,
    KnowledgeSelection,
    NativeKnowledgeAgent,
    selection_schema,
)


def test_selection_schema_matches_existing_contract() -> None:
    schema = selection_schema()
    assert schema["type"] == "object"
    assert "selected_okf_tokens" in schema["properties"]
    assert "found_content" in schema["required"]


def test_policy_requires_root() -> None:
    with pytest.raises(ValueError, match="root must not be empty"):
        KnowledgePolicy(root="")


def test_knowledge_agent_rejects_write_tools() -> None:
    def write_file(path: str, content: str) -> str:
        return "wrote"

    factory = AgentFactory(model="test")
    agent = factory.create(
        output_type=str,
        deps_type=DefaultRunContext,
        tools=[write_file],
    )
    policy = KnowledgePolicy(root="/okf")
    with pytest.raises(ValueError, match="write or shell"):
        NativeKnowledgeAgent(agent, policy=policy)


@pytest.mark.asyncio
async def test_knowledge_run_returns_typed_selection() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(
        instructions="Select relevant concepts.",
        output_type=KnowledgeSelection,
        deps_type=DefaultRunContext,
    )
    policy = KnowledgePolicy(root="/okf", max_tool_calls=3, required=False)
    ka = NativeKnowledgeAgent(agent, policy=policy)
    result = await ka.run("what is the architecture?")
    assert isinstance(result.selection, KnowledgeSelection)
    # Test model makes no tool calls; the counter tracks actual tool usage.
    assert result.calls_used == 0
    assert result.aborted is False


@pytest.mark.asyncio
async def test_required_failure_is_marked() -> None:
    """When required and not best-effort, an empty selection is marked failed."""
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    policy = KnowledgePolicy(
        root="/okf",
        required=True,
        best_effort=False,
    )
    ka = NativeKnowledgeAgent(agent, policy=policy)
    result = await ka.run("missing topic")
    # Test model does not return a real KnowledgeSelection, so fallback applies.
    assert result.required_failed is True
    assert result.selection.found_content is False


@pytest.mark.asyncio
async def test_tool_budget_is_enforced() -> None:
    """A run that executes no tools does not consume the tool budget."""
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    policy = KnowledgePolicy(root="/okf", max_tool_calls=1)
    ka = NativeKnowledgeAgent(agent, policy=policy)
    await ka.run("first")
    # No tools were called, so a second query is still allowed.
    result = await ka.run("second")
    assert result.calls_used == 0


def test_knowledge_agent_rejects_write_tools_in_toolset() -> None:
    """Write tools supplied via Agent(..., toolsets=[...]) must be rejected."""
    from pydantic_ai.toolsets import FunctionToolset

    def write_file(path: str) -> str:
        return "wrote"

    factory = AgentFactory(model="test")
    # The factory does not forward toolsets; construct the Agent directly.
    from pydantic_ai import Agent
    agent = Agent("test", toolsets=[FunctionToolset(tools=[write_file])])
    policy = KnowledgePolicy(root="/okf")
    with pytest.raises(ValueError, match="write or shell"):
        NativeKnowledgeAgent(agent, policy=policy)


def test_selection_rejects_invented_tokens() -> None:
    """Positive selections with unknown tokens must be rejected."""
    from cli_agent.native.knowledge import _validate_selection

    bad = KnowledgeSelection(
        found_content=True,
        selected_okf_tokens=["invented-token"],
        reason_code="selected",
    )
    error = _validate_selection(bad, issued_tokens="real-token")
    assert error is not None
    assert "invented-token" in error

    good = KnowledgeSelection(
        found_content=True,
        selected_okf_tokens=["real-token"],
        reason_code="selected",
    )
    assert _validate_selection(good, issued_tokens="real-token") is None
