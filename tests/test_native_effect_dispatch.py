"""One native deferred batch, one product dispatch, strict call identities."""
from types import SimpleNamespace
import asyncio

import pytest
from pydantic_ai import DeferredToolRequests, ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.toolsets import ExternalToolset

from cli_agent.native.runtime import create_product_phase
from cli_agent.native.toolsets import PolicyToolset
from cli_agent.runtime.product_phase import PhaseRunState
from cli_agent.runtime.agent_conversation import ConversationMixin


def runner():
    agent = SimpleNamespace()
    agent._append_tool_error = ConversationMixin._append_tool_error.__get__(agent)
    return create_product_phase(agent, messages=[], tools=[], routes={}, enabled_server_names=None,
                        max_tool_calls=10, phase="main", knowledge_state=None,
                        max_concept_reads=None, state=PhaseRunState())


def admit(phase, calls):
    phase.admit_response({"role": "assistant", "content": "", "tool_calls": [
        {"id": call_id, "function": {"name": name, "arguments": args}}
        for call_id, name, args in calls
    ]}, {"write", "read"})


@pytest.mark.asyncio
async def test_batch_dispatches_once_using_admitted_arguments(monkeypatch):
    phase = runner()
    admit(phase, [("one", "write", '{"path":"original"}'), ("two", "read", {})])
    # The framework may reorder calls or transform its own args; effects use
    # only the original admitted batch in product order.
    requests = DeferredToolRequests(calls=[
        ToolCallPart("read", {}, "two"),
        ToolCallPart("write", {"path": "tampered"}, "one"),
    ])
    observed = []

    async def dispatch(agent, *, tool_calls, messages, **kwargs):
        observed.append(tool_calls)
        messages.extend({"role": "tool", "tool_call_id": c["id"], "content": c["id"]}
                        for c in tool_calls)
        return False

    monkeypatch.setattr("cli_agent.native.runtime.dispatch_batch", dispatch)
    results = await phase.resolve_deferred(None, requests)
    assert [c["id"] for c in observed[0]] == ["one", "two"]
    assert observed[0][0]["function"]["arguments"] == '{"path":"original"}'
    assert set(results.calls) == {"one", "two"}
    with pytest.raises(RuntimeError, match="already resolved"):
        await phase.resolve_deferred(None, requests)
    assert len(observed) == 1


@pytest.mark.asyncio
async def test_concurrent_resolution_cannot_repeat_an_effect(monkeypatch):
    phase = runner()
    admit(phase, [("one", "write", {})])
    requests = DeferredToolRequests(calls=[ToolCallPart("write", {}, "one")])
    entered, finish = asyncio.Event(), asyncio.Event()

    async def dispatch(*args, **kwargs):
        entered.set()
        await finish.wait()
        kwargs["messages"].append({"role": "tool", "tool_call_id": "one", "content": "ok"})
        return False

    monkeypatch.setattr("cli_agent.native.runtime.dispatch_batch", dispatch)
    first = asyncio.create_task(phase.resolve_deferred(None, requests))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        with pytest.raises(RuntimeError, match="already resolved"):
            await phase.resolve_deferred(None, requests)
    finally:
        finish.set()
        await first


@pytest.mark.asyncio
async def test_missing_current_result_cannot_be_filled_from_prior_messages(monkeypatch):
    phase = runner()
    admit(phase, [("one", "write", {})])
    # A previous message (or UI hook) must not supply a return for an effect
    # that does not return a result during this dispatch.
    phase.messages.append({"role": "tool", "tool_call_id": "one", "content": "stale"})

    async def no_result(*args, **kwargs):
        return False

    monkeypatch.setattr("cli_agent.native.runtime.dispatch_batch", no_result)
    results = await phase.resolve_deferred(None, DeferredToolRequests(
        calls=[ToolCallPart("write", {}, "one")],
    ))
    assert isinstance(results.calls["one"], ToolFailed)


@pytest.mark.asyncio
async def test_policy_toolset_is_external_live_and_does_not_duplicate_capability_tools():
    phase = SimpleNamespace(native_evidence_names={"evidence"})
    catalog = []
    phase.get_tools = lambda: catalog
    toolset = PolicyToolset(phase)
    assert isinstance(toolset, ExternalToolset)
    catalog.extend([
        {"function": {"name": "external", "parameters": {"type": "object"}}},
        {"function": {"name": "evidence", "parameters": {"type": "object"}}},
    ])
    tools = await toolset.get_tools(None)
    assert set(tools) == {"external"}
    assert tools["external"].tool_def.kind == "external"
    assert phase.offered_names == {"external", "evidence"}
    with pytest.raises(NotImplementedError):
        await toolset.call_tool("external", {}, None, tools["external"])
    catalog.clear()
    assert await toolset.get_tools(None) == {}
    assert phase.offered_names == set()
