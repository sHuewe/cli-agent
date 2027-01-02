"""Agent-loop internal tool ordering, failure and callback regressions."""
from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from cli_agent.runtime import product_phase
from cli_agent.runtime.agent_conversation import ConversationMixin
from cli_agent.settings.config import LoggingConfig
from cli_agent.state.product_evidence import ProductEvidenceSession
from cli_agent.evidence.capability import ADD_EVIDENCE_TOOL_NAME
from cli_agent.state.plan import COMPLETE_PLAN_STEP_TOOL_NAME, CREATE_PLAN_TOOL_NAME, PLAN_TOOL_NAME
from cli_agent.state.sub_runs import START_SUB_RUN, sub_run_tool
from cli_agent.platform.artifact_publication import PUBLISH_TOOL_NAME, PUBLISH_TOOL


class Model:
    def __init__(self, tool_calls):
        self.replies = [
            {"role": "assistant", "content": "", "tool_calls": tool_calls},
            {"role": "assistant", "content": "Finished"},
        ]
        self.seen = []

    async def chat(self, *, messages, tools):
        self.seen.append(copy.deepcopy(messages))
        return self.replies.pop(0)


def call(name, arguments, call_id):
    return {
        "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


async def run_internal(calls, *, monkeypatch=None):
    events = []
    evidence = ProductEvidenceSession()
    model = Model(calls)

    async def callback(kind, data):
        events.append((kind, dict(data)))

    agent = SimpleNamespace(
        _evidence_state=evidence,
        model_client=model,
        logging_config=LoggingConfig(),
        _agui_frontend_tools={},
        event_callback=callback,

        _trace_diagnostic=lambda *a, **k: None,
    )
    agent._append_tool_error = ConversationMixin._append_tool_error.__get__(agent)
    agent._discard_rejected_tool_call = ConversationMixin._discard_rejected_tool_call.__get__(agent)
    messages = [{"role": "system", "content": "Rules"}]
    output = await product_phase.run_product_phase(
        agent, messages=messages, tools=[*evidence.tool_definitions(), sub_run_tool(agent), PUBLISH_TOOL],
        routes={}, enabled_server_names=None, max_tool_calls=10, phase="main",
    )
    return output, agent, messages, events, model


@pytest.mark.asyncio
async def test_bad_plan_reports_error_without_fake_success_and_keeps_next_answer():
    output, agent, messages, events, model = await run_internal([
        call(PLAN_TOOL_NAME, {"steps": [{"id": "missing"}]}, "plan-1"),
    ])
    assert output == "Finished"
    assert agent._evidence_state.plan is None
    result = next(m for m in messages if m.get("tool_call_id") == "plan-1")
    response = json.loads(result["content"])
    assert response["status"] == "error"
    assert events == [
        ("tool_started", {"call_id": "plan-1", "tool": PLAN_TOOL_NAME}),
        ("tool_finished", {"call_id": "plan-1", "tool": PLAN_TOOL_NAME, "status": "error"}),
    ]
    assert len(model.seen) == 2


@pytest.mark.asyncio
async def test_create_update_and_complete_plan_calls_preserve_batch_order():
    initial = {"goal": "Read", "steps": [
        {"id": "read", "description": "Read source", "status": "pending"},
    ]}
    patch = {"steps": [{"id": "read", "status": "in_progress"}]}
    _, agent, messages, _, _ = await run_internal([
        call(PLAN_TOOL_NAME, patch, "too-early"),
        call(CREATE_PLAN_TOOL_NAME, initial, "create"),
        call(PLAN_TOOL_NAME, patch, "update"),
        call(COMPLETE_PLAN_STEP_TOOL_NAME, {"step_id": "read", "evidence_refs": []}, "complete"),
    ])
    results = [(m["tool_call_id"], json.loads(m["content"])["status"])
               for m in messages if m.get("role") == "tool"]
    assert results == [("too-early", "error"), ("create", "created"), ("update", "updated"),
                       ("complete", "updated")]
    assert agent._evidence_state.plan["steps"][0]["status"] == "completed"
    assert agent._evidence_state.plan["steps"][0]["evidence_refs"] == []
    response = next(json.loads(m["content"]) for m in messages if m.get("tool_call_id") == "complete")
    assert "recommended" in response["message"]
    args = next(c["function"]["arguments"] for m in messages for c in m.get("tool_calls", [])
                if c["id"] == "complete")
    assert (json.loads(args) if isinstance(args, str) else args) == {"step_id": "read", "evidence_refs": []}


@pytest.mark.asyncio
async def test_evidence_update_failure_is_protocol_complete_and_correctable():
    output, agent, messages, events, model = await run_internal([
        call(ADD_EVIDENCE_TOOL_NAME, {
            "id": "fact", "type": "observation",
            "statement": "No trusted source", "source_refs": ["S999"],
        }, "evidence-1"),
    ])
    assert output == "Finished"
    assert agent._evidence_state.evidences == {}
    tool = next(m for m in messages if m.get("tool_call_id") == "evidence-1")
    assert "NOT applied" in tool["content"]
    internal = messages[1]["tool_calls"][0]
    assert "S999" in str(internal["function"]["arguments"])
    assert events[-1][1]["status"] == "error"


@pytest.mark.asyncio
async def test_bad_subrun_call_reports_failure_without_running_mcp(monkeypatch):
    invoked = []
    async def fake_subrun(*args, **kwargs):
        invoked.append((args, kwargs))
        raise ValueError("No valid evidence IDs")
    monkeypatch.setattr(product_phase, "execute_sub_run", fake_subrun)
    output, agent, messages, events, model = await run_internal([
        call(START_SUB_RUN, {"task": "Find evidence", "skills": []}, "subrun-1"),
    ])
    assert output == "Finished"
    assert len(invoked) == 1
    result = json.loads(next(m for m in messages if m.get("tool_call_id") == "subrun-1")["content"])
    assert result == {"status": "failed", "error": "No valid evidence IDs"}
    assert [kind for kind, _ in events] == ["tool_started", "tool_finished"]
    assert events[-1][1]["status"] == "error"


@pytest.mark.asyncio
async def test_publish_validation_rejects_partial_arguments_without_side_effect(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("register_artifact called with incomplete arguments")
    monkeypatch.setattr(product_phase, "register_artifact", unexpected)
    output, agent, messages, events, model = await run_internal([
        call(PUBLISH_TOOL_NAME, {"path": "data/result.json"}, "publish-1"),
    ])
    assert output == "Finished"
    result = next(m for m in messages if m.get("tool_call_id") == "publish-1")
    assert "Could not publish download" in result["content"]
    assert events[-1][1]["status"] == "error"


@pytest.mark.asyncio
async def test_mixed_internal_batch_reports_events_for_each_call(monkeypatch):
    async def fake_subrun(*args, **kwargs):
        return {"status": "partial", "evidence_ids": [], "summary": "No evidence"}
    monkeypatch.setattr(product_phase, "execute_sub_run", fake_subrun)
    output, agent, messages, events, model = await run_internal([
        call(CREATE_PLAN_TOOL_NAME, {
            "goal": "Study readings",
            "steps": [{"id": "read", "description": "Read source", "status": "in_progress"}],
        }, "plan-1"),
        call(START_SUB_RUN, {"task": "Investigate one defined source", "skills": []}, "sub-1"),
        call(PUBLISH_TOOL_NAME, {"path": "a"}, "pub-1"),
    ])
    assert output == "Finished"
    assert agent._evidence_state.plan["steps"][0]["id"] == "read"
    names = [item["tool_call_id"] for item in messages if item.get("role") == "tool"]
    assert names == ["plan-1", "sub-1", "pub-1"]
    assert [event[0] for event in events] == [
        "tool_started", "tool_finished",
        "tool_started", "tool_finished",
        "tool_started", "tool_finished",
    ]
    assert events[-1][1]["status"] == "error"



@pytest.mark.asyncio
async def test_malformed_internal_calls_never_reach_effect_dispatch(monkeypatch):
    attempted = []

    async def forbidden_dispatch(*args, **kwargs):
        attempted.append(kwargs)
        raise AssertionError("Invalid calls must not reach effect dispatch")

    monkeypatch.setattr("cli_agent.native.runtime.dispatch_batch", forbidden_dispatch)
    output, agent, _, events, model = await run_internal([
        call(PLAN_TOOL_NAME, None, "plan-invalid"),
        call(START_SUB_RUN, [], "sub-invalid"),
        call(PUBLISH_TOOL_NAME, False, "pub-invalid"),
    ])
    assert output == "Finished"
    assert agent._evidence_state.plan is None
    assert not attempted and not events
    errors = [message["content"] for message in model.seen[1] if message.get("role") == "tool"]
    assert len(errors) == 3 and all("JSON object" in error for error in errors)



@pytest.mark.parametrize("preceding_result", [False, True])
async def test_evidence_validation_cancellation_is_never_masked_or_reported_as_success(monkeypatch, preceding_result):
    from cli_agent.evidence.capability import EvidenceCapability
    from cli_agent.native import evidence as product_evidence
    entered = asyncio.Event()
    evidence_states = []
    trace = []
    async def pause(self, ctx, evidence, record):
        evidence_states.append(evidence)
        entered.set()
        await asyncio.Event().wait()

    def record(agent, event, **payload):
        if event == "tool.result":
            trace.append(payload)

    monkeypatch.setattr(EvidenceCapability, "_validate", pause)
    monkeypatch.setattr(product_evidence, "trace_event", record)
    original_capabilities = product_evidence.evidence_capabilities
    from cli_agent.native import runtime
    def validating(phase, **kwargs):
        phase.agent._evidence_state.register_result("source", tool_name="sensor", content="value")
        phase.agent._evidence_validation_enabled = True
        return original_capabilities(phase, **kwargs)
    monkeypatch.setattr(runtime, "evidence_capabilities", validating)
    calls = []
    if preceding_result:
        calls.append(call(CREATE_PLAN_TOOL_NAME, {
            "goal": "Check evidence",
            "steps": [{"id": "read", "description": "Read source", "status": "in_progress"}],
        }, "plan-first"))
    calls.append(call(ADD_EVIDENCE_TOOL_NAME, {"id": "cancelled", "type": "observation",
                      "statement": "value", "source_refs": ["S1"]}, "evidence-cancelled"))
    task = asyncio.create_task(run_internal(calls))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not evidence_states[0].evidences
    cancelled = [item for item in trace if item.get("call_id") == "evidence-cancelled"]
    assert len(cancelled) == 1
    assert cancelled[0]["status"] == "cancelled"
    assert "result" not in cancelled[0]
