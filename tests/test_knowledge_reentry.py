from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from cli_agent.runtime.agent import CliAgent


@pytest.mark.asyncio
async def test_reentry_limits_duplicates_and_preserves_structured_payload():
    agent = object.__new__(CliAgent)
    agent._knowledge_reentry_calls = 0
    agent._knowledge_reentry_seen = set()
    agent._collect_knowledge = AsyncMock(return_value=json.dumps({
        "found_content": True, "content": [{"concept": "architecture.md", "content": "x"}]
    }))

    first = await agent._request_additional_knowledge("Architecture details?")
    assert not first.isError
    assert first.structuredContent["knowledge"]["found_content"] is True
    duplicate = await agent._request_additional_knowledge(" architecture   DETAILS? ")
    assert duplicate.structuredContent["status"] == "no_new_information"
    assert agent._collect_knowledge.await_count == 1
    second = await agent._request_additional_knowledge("Deployment requirements?")
    assert second.structuredContent["status"] == "ok"
    for question in ("Third detail?", "Fourth detail?", "Fifth detail?"):
        result = await agent._request_additional_knowledge(question)
        assert result.structuredContent["status"] == "ok"
    sixth = await agent._request_additional_knowledge("Sixth detail?")
    assert sixth.structuredContent["status"] == "limit_reached"
    assert agent._collect_knowledge.await_count == 5


@pytest.mark.asyncio
async def test_reentry_rejects_invalid_and_handles_failure():
    agent = object.__new__(CliAgent)
    agent._knowledge_reentry_calls = 0
    agent._knowledge_reentry_seen = set()
    agent._collect_knowledge = AsyncMock(side_effect=RuntimeError("unavailable"))
    assert (await agent._request_additional_knowledge("")).isError
    assert (await agent._request_additional_knowledge("x" * 2001)).isError
    result = await agent._request_additional_knowledge("What is Service A?")
    assert result.isError
    assert result.structuredContent["status"] == "error"








@pytest.mark.asyncio
async def test_reentry_context_remembers_verified_source_ids_not_contents():
    from cli_agent.context.agent_knowledge import (
        knowledge_reentry_context, remember_knowledge_sources, reset_knowledge_reentry_context,
    )

    agent = object.__new__(CliAgent)
    agent._knowledge_reentry_calls = 0
    agent._knowledge_reentry_seen = set()
    reset_knowledge_reentry_context(agent, "Original multi-part question")
    remember_knowledge_sources(agent, json.dumps({
        "found_content": True, "content": [{"concept": "a.md", "content": "Private source text"}],
    }))
    assert knowledge_reentry_context(agent) == {}

    async def collect(question):
        assert question == "Missing detail?"
        context = knowledge_reentry_context(agent)["reentry_context"]
        assert context["original_user_request"] == "Original multi-part question"
        assert context["previously_selected_sources"] == [{"backend": "okf", "concept": "a.md"}]
        assert "Private source text" not in json.dumps(context)
        return json.dumps({"found_content": True, "backend": "chroma",
                           "content": [{"id": "chunk-1", "content": "Another source"}]})

    agent._collect_knowledge = AsyncMock(side_effect=collect)
    result = await agent._request_additional_knowledge("Missing detail?")
    assert not result.isError
    context = knowledge_reentry_context(agent)["reentry_context"]
    assert context["previously_selected_sources"] == [
        {"backend": "okf", "concept": "a.md"}, {"backend": "chroma", "id": "chunk-1"},
    ]
    reset_knowledge_reentry_context(agent, "New task")
    assert knowledge_reentry_context(agent)["reentry_context"]["previously_selected_sources"] == []


@pytest.mark.asyncio
async def test_explicit_reentry_limit_overrides_default():
    agent = object.__new__(CliAgent)
    agent._knowledge_reentry_calls = 0
    agent._knowledge_reentry_seen = set()
    agent.max_additional_knowledge_calls = 2
    agent._collect_knowledge = AsyncMock(return_value=None)
    await agent._request_additional_knowledge("First detail?")
    await agent._request_additional_knowledge("Second detail?")
    result = await agent._request_additional_knowledge("Third detail?")
    assert result.structuredContent["status"] == "limit_reached"
    assert agent._collect_knowledge.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("found_content", [False, True])
async def test_reentry_returns_incomplete_status_and_unmodified_payload(found_content):
    agent = object.__new__(CliAgent)
    agent._knowledge_reentry_calls = 0
    agent._knowledge_reentry_seen = set()
    payload = {
        "found_content": found_content,
        "retrieval_incomplete": True,
        "termination_reason": "tool_budget",
        "coverage": "partial",
        "open_questions": [{"question": "Missing detail?", "reason": "Not explored.", "priority": "high"}],
        **({"content": [{"concept": "a.md", "content": "Original source text"}]}
           if found_content else {"reason_code": "retrieval_incomplete", "selected_okf_tokens": []}),
    }
    agent._collect_knowledge = AsyncMock(return_value=json.dumps(payload))
    result = await agent._request_additional_knowledge("Focused question?")
    assert result.isError is False
    assert result.structuredContent == {"status": "incomplete", "knowledge": payload}
