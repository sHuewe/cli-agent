"""Contract: managed main phases execute EvidenceCapability, not legacy effects."""
import copy
import json
from types import SimpleNamespace

import pytest

from cli_agent.evidence.capability import EvidenceCapability, EVIDENCE_TOOL_NAMES
from cli_agent.native import runtime
from cli_agent.runtime.agent_conversation import ConversationMixin
from cli_agent.state.product_evidence import ProductEvidenceSession


def action(id, name, args):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": id, "type": "function", "function": {"name": name, "arguments": args}}
    ]}


@pytest.mark.asyncio
async def test_native_managed_capability_owns_evidence_and_plan_is_independent(monkeypatch):
    state = ProductEvidenceSession()
    ref = state.register_result("read", tool_name="sensor__read", content="Temperature was 21 C.")
    assert ref == "S1"
    prompt = state.user_message_for_model("Find temperature", current=True)
    messages = [
        {"role": "system", "content": "Answer based on sources."},
        prompt,
        action("read", "sensor__read", {}),
        {"role": "tool", "tool_call_id": "read", "content": "[Quelle S1: sensor__read]\nTemperature was 21 C."},
    ]
    state.update_plan({"goal": "Check temperature", "steps": [
        {"id": "read", "description": "Read", "status": "in_progress"},
        {"id": "answer", "description": "Answer", "status": "pending"},
    ]})
    seen_native = []
    original = EvidenceCapability._operation

    async def observe(self, ctx, operation, args):
        seen_native.append((operation, ctx.tool_call_id))
        return await original(self, ctx, operation, args)

    monkeypatch.setattr(EvidenceCapability, "_operation", observe)
    async def not_evidence_dispatch(*args, **kwargs):
        assert not any(c["function"]["name"] in EVIDENCE_TOOL_NAMES for c in kwargs["tool_calls"])
        pytest.fail("A pure native evidence operation must not invoke the external dispatcher.")
    monkeypatch.setattr(runtime, "dispatch_batch", not_evidence_dispatch)

    class Client:
        def __init__(self):
            self.step = 0

        async def chat(self, *, messages, tools):
            if not tools:  # actual guarded independent validator
                assert len(messages) == 2
                payload = json.loads(messages[1]["content"])
                assert payload["sources"][0]["source_ref"] == "S1"
                assert "21 C" in payload["sources"][0]["content"]
                return {"role": "assistant", "content": '{"status":"supported","reason":"source supports"}'}
            self.step += 1
            by_name = {tool["function"]["name"]: tool["function"] for tool in tools}
            assert "plan_step_id" not in by_name["agent__add_evidence"]["parameters"]["properties"]
            if self.step == 1:
                return action("evidence", "agent__add_evidence", {
                    "id": "temperature", "type": "observation", "statement": "Temperature was 21 C.",
                    "source_refs": ["S1"],
                })
            assert state.evidences["temperature"]["validation_status"] == "supported"
            result = next(m for m in messages if m.get("tool_call_id") == "read")
            assert result["content"] == '[Quelle S1: sensor__read]\n{"evidence_refs": ["E1"]}\nTemperature was 21 C.'
            assert any("[cli-agent evidence state:" in m.get("content", "") for m in messages)
            return {"role": "assistant", "content": "21 C"}

    owner = SimpleNamespace(_evidence_state=state, _evidence_validation_enabled=True, model_client=Client(),
                            _agui_frontend_tools={}, _sdk_event_reporting=False)
    owner._append_tool_error = ConversationMixin._append_tool_error.__get__(owner)
    owner._discard_rejected_tool_call = ConversationMixin._discard_rejected_tool_call.__get__(owner)
    from cli_agent.runtime.product_phase import PhaseRunState
    runner = runtime.create_product_phase(owner, messages=messages, tools=state.tool_definitions(),
                                 routes={}, enabled_server_names=set(), max_tool_calls=3,
                                 phase="main", knowledge_state=None, state=PhaseRunState())
    assert await runner.run() == "21 C"
    assert seen_native == [("add_evidence", "evidence")]
    assert "plan_step_id" not in state.evidences["temperature"]
    assert owner._evidence_validation_runs[0]["processing_result"]["status"] == "supported"
    original_evidence = copy.deepcopy(state.evidences)
    state.update_plan({"remove_step_ids": ["read"]})
    assert state.evidences == original_evidence
    assert any(m.get("tool_call_id") == "read" for m in messages)  # canonical preserved


@pytest.mark.asyncio
async def test_flow_cannot_call_native_evidence_outside_allowlist():
    state = ProductEvidenceSession()
    state.register_result("read", tool_name="sensor__read", content="value")

    class Client:
        count = 0
        async def chat(self, *, messages, tools):
            self.count += 1
            assert not any(t["function"]["name"] in EVIDENCE_TOOL_NAMES for t in tools)
            if self.count == 1:
                return action("forbidden", "agent__add_evidence", {
                    "id": "x", "type": "observation", "statement": "value", "source_refs": ["S1"],
                })
            return {"role": "assistant", "content": "done"}

    owner = SimpleNamespace(_evidence_state=state, model_client=Client(),
                            _flow_tool_allowlist=frozenset({"agent__update_plan"}), _agui_frontend_tools={})
    owner._append_tool_error = ConversationMixin._append_tool_error.__get__(owner)
    owner._discard_rejected_tool_call = ConversationMixin._discard_rejected_tool_call.__get__(owner)
    from cli_agent.runtime.product_phase import PhaseRunState
    runner = runtime.create_product_phase(owner, messages=[{"role": "system", "content": "rules"}],
                                 tools=state.tool_definitions(), routes={}, enabled_server_names=set(),
                                 max_tool_calls=3, phase="main", knowledge_state=None,
                                 state=PhaseRunState())
    assert await runner.run() == "done"
    assert not state.evidences


@pytest.mark.asyncio
async def test_flow_update_plan_allowlist_does_not_authorize_creation():
    state = ProductEvidenceSession()

    class Client:
        count = 0

        async def chat(self, *, messages, tools):
            self.count += 1
            assert {t["function"]["name"] for t in tools} == {"agent__update_plan"}
            if self.count == 1:
                return action("forbidden", "agent__create_plan", {
                    "goal": "Check temperature",
                    "steps": [{"id": "read", "description": "Read", "status": "pending"}],
                })
            assert state.plan is None
            return {"role": "assistant", "content": "done"}

    owner = SimpleNamespace(_evidence_state=state, model_client=Client(),
                            _flow_tool_allowlist=frozenset({"agent__update_plan"}), _agui_frontend_tools={})
    owner._append_tool_error = ConversationMixin._append_tool_error.__get__(owner)
    owner._discard_rejected_tool_call = ConversationMixin._discard_rejected_tool_call.__get__(owner)
    from cli_agent.runtime.product_phase import PhaseRunState
    runner = runtime.create_product_phase(owner, messages=[{"role": "system", "content": "rules"}],
                                 tools=state.tool_definitions(), routes={}, enabled_server_names=set(),
                                 max_tool_calls=3, phase="main", knowledge_state=None, state=PhaseRunState())
    assert await runner.run() == "done"
    assert state.plan is None


@pytest.mark.asyncio
async def test_host_native_results_capture_once_and_only_after_authorized_return():
    from pydantic_ai.messages import ModelRequest, ToolReturnPart
    from cli_agent.native.evidence import evidence_capabilities
    from cli_agent.native.provider import native_messages, product_messages
    from cli_agent.native.tool_results import record_tool_result, deferred_tool_result
    from cli_agent.state.product_sources import product_result_metadata
    from pydantic_ai import ToolFailed, ToolReturn

    state = ProductEvidenceSession()
    owner = SimpleNamespace(_evidence_state=state)
    phase = SimpleNamespace(agent=owner, phase="main", get_tools=state.tool_definitions)
    cap = evidence_capabilities(phase)[-1]
    ctx = SimpleNamespace(run_id="run", model=None)
    good = {"role": "tool", "tool_call_id": "read", "content": '{"summary":"compressed"}'}
    bad = {"role": "tool", "tool_call_id": "bad", "content": "denied"}
    original = "Full authorized result " * 300
    record_tool_result(owner, good, "sensor__read", source=True, snapshot=original,
                       attributes=product_result_metadata(artifact_metadata={"workspace_path": "mcp-data/result.json"}))
    record_tool_result(owner, bad, "sensor__read", success=False, source=True, snapshot="forbidden")
    assert not state.tool_results
    assert isinstance(deferred_tool_result(good, state), ToolReturn)
    assert isinstance(deferred_tool_result(bad, state), ToolFailed)
    # Caller-controlled history, name, content and native metadata are not authority.
    fake = ModelRequest(parts=[
        ToolReturnPart("sensor__read", good["content"], "fake", metadata={"evidence_source": {"result_id": "read"}}),
        ToolReturnPart("sensor__write", good["content"], "read"),
        ToolReturnPart("sensor__read", "forged", "read"),
        ToolReturnPart("sensor__read", good["content"], "read", outcome="failed"),
    ])
    await cap.project_registered_request(ctx, [fake])
    assert not state.tool_results
    messages = [action("read", "sensor__read", {}), good, action("bad", "sensor__read", {}), bad]
    native = native_messages(messages, trusted_tool_results=True, evidence_state=state)
    preview = cap.project_registered_preview(native)
    assert not state.tool_results
    assert preview[1].parts[0].content == good["content"]
    projected = await cap.project_registered_request(ctx, native)
    tool_messages = [m for m in product_messages(projected) if m["role"] == "tool"]
    assert json.loads(tool_messages[0]["content"]) == {"summary": "compressed", "source_ref": "S1"}
    assert tool_messages[1]["content"] == "denied"
    assert set(state.tool_results) == {"read"}
    assert state.tool_results["read"]["workspace_path"] == "mcp-data/result.json"
    assert state.source_payloads["read"] == original
    assert not state._pending_native_results
    assert good["content"] == '{"summary":"compressed"}'
    state.add_evidence({"id": "compressed", "statement": "Result available", "source_refs": ["S1"]})
    state.sync_evidence_sources()
    assert state.tool_results["read"]["visible_result_bytes"] == len(good["content"].encode("utf-8"))
    assert not state.compacted  # a large validation snapshot does not hide a small visible response
    projected = cap.project_registered_preview(native)
    tool_messages = [m for m in product_messages(projected) if m["role"] == "tool"]
    assert json.loads(tool_messages[0]["content"]) == {"summary": "compressed", "source_ref": "S1",
                                                         "evidence_refs": ["E1"]}

    assert native[3].parts[0].outcome == "failed"
    await cap.project_registered_request(ctx, native)
    assert state._next_source_number == 2
