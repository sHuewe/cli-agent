from __future__ import annotations

import json
from types import SimpleNamespace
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


@pytest.mark.parametrize("mode", ["okf", "hybrid"])
def test_knowledge_prompt_matches_available_backends(mode):
    agent = object.__new__(CliAgent)
    agent._vector_config = None if mode == "okf" else SimpleNamespace(
        mode="okf",
    )
    agent._vector_session = None if mode == "okf" else object()
    agent._okf_options = None
    agent._knowledge_instructions = None
    agent._knowledge_tools = [{"function": {"name": "vector__knowledge_search"}}]
    prompt = agent._build_knowledge_system_prompt()
    if mode == "okf":
        assert "root_index" in prompt
    else:
        assert "initial_search" in prompt
    assert "vector__knowledge_search" in prompt


@pytest.mark.asyncio
async def test_disabled_okf_hybrid_does_not_call_embedding_or_knowledge_loop():
    from cli_agent.runtime.agent_conversation import ConversationMixin

    class Harness(ConversationMixin):
        pass

    agent = Harness()
    agent._okf_options = SimpleNamespace(required=True)
    agent._okf_enabled = False
    agent._vector_config = SimpleNamespace(mode="okf", required=True)
    agent._vector_session = SimpleNamespace(search=AsyncMock(side_effect=AssertionError("Embedding service must not be contacted")))
    agent._knowledge_session = object()
    agent._run_model_loop = AsyncMock(side_effect=AssertionError("Knowledge loop must not run"))
    assert await agent._collect_knowledge("A private OKF question") is None
    agent._vector_session.search.assert_not_awaited()
    agent._run_model_loop.assert_not_awaited()


@pytest.mark.asyncio
async def test_optional_hybrid_vector_start_failure_uses_okf_only():
    from cli_agent.runtime.agent_conversation import ConversationMixin

    class Harness(ConversationMixin):
        pass

    agent = Harness()
    agent._okf_options = SimpleNamespace(required=True, max_tool_calls=4, max_concept_reads=3)
    agent._okf_enabled = True
    agent._vector_config = SimpleNamespace(mode="okf", required=False)
    agent._vector_session = None
    agent._knowledge_session = object()
    agent._knowledge_tools = [{"function": {"name": "okf__knowledge_read"}}, {"function": {"name": "vector__knowledge_search"}}]
    agent._knowledge_routes = {
        "okf__knowledge_index": (SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(
            structuredContent={"kind": "index", "path": ".", "entries": []}, isError=False, content=[]
        ))), "knowledge_index", SimpleNamespace(name="okf")),
        "vector__knowledge_search": (object(), "knowledge_search", SimpleNamespace(name="vector")),
    }
    agent.history = []
    agent._build_knowledge_system_prompt = lambda **kwargs: "okf-only" if not kwargs["vector_active"] else "hybrid"
    agent._trace_diagnostic = lambda *args: None
    agent._run_model_loop = AsyncMock(return_value='{"found_content":false,"selected_okf_tokens":[],"warnings":[],"reason_code":"not_applicable"}')
    assert await agent._collect_knowledge("question") is None
    kwargs = agent._run_model_loop.await_args.kwargs
    assert kwargs["messages"][0]["content"] == "okf-only"
    assert [tool["function"]["name"] for tool in kwargs["tools"]] == ["okf__knowledge_read"]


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
