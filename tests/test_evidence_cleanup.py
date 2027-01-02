"""Regression tests for tool-free, atomic session evidence cleanup."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from cli_agent.state.product_evidence import ProductEvidenceSession
from cli_agent.evidence.cleanup import apply_cleanup_delta
from cli_agent.native.evidence import evidence_capabilities
from cli_agent.state.evidence_diagnostics import conversation_history_for_cleanup, reset_cleanup_tracking



def evidence_state(count=4):
    state = ProductEvidenceSession()
    state.tool_results = {
        f"call-{i}": {"source_ref": f"S{i+1}", "tool_name": "sensor__read"}
        for i in range(count)
    }
    state.evidences = {
        f"e{i}": {
            "id": f"e{i}",
            "type": "observation",
            "statement": f"Measured temperature {i}; keep scope and uncertainty",
            "tool_calls": [{"call_id": f"call-{i}", "source_ref": f"S{i+1}",
                            "tool_name": "sensor__read", "description": "measurement"}],
        }
        for i in range(count)
    }
    return state


def test_batch_removal_is_atomic_and_refreshes_state():
    s = evidence_state()
    with pytest.raises(ValueError):
        s.remove_evidence({"evidence_ids": ["e0", "missing"]})
    assert len(s.evidences) == 4
    assert s.remove_evidence({"evidence_ids": ["e0", "e1"]}) == {
        "removed": ["e0", "e1"], "remaining": 2
    }
    assert set(s.evidences) == {"e2", "e3"}


def test_delta_merge_unions_trusted_sources():
    s = evidence_state()
    delta = {
        "remove": [{"id": "e3", "reason": "duplicate"}],
        "update": [{"id": "e2", "statement": "Concise equivalent conclusion"}],
        "merge": [{"target_id": "e0", "source_ids": ["e1"],
                   "statement": "Combined measured temperatures 0 and 1"}],
    }
    assert apply_cleanup_delta(s, delta)
    assert set(s.evidences) == {"e0", "e2"}
    assert s.evidences["e0"]["statement"] == "Combined measured temperatures 0 and 1"
    assert [x["source_ref"] for x in s.evidences["e0"]["tool_calls"]] == ["S1", "S2"]


@pytest.mark.parametrize("delta", [
    {"remove": [], "update": [], "merge": [] , "unexpected": []},
    {"remove": [{"id": "e0", "reason": "duplicate"}],
     "update": [{"id": "e0", "statement": "new"}], "merge": []},
    {"remove": [], "update": [], "merge": [
        {"target_id": "e0", "source_ids": ["e1", "e1"], "statement": "same"}]},
    {"remove": [], "update": [], "merge": [
        {"target_id": "e0", "source_ids": ["not-found"], "statement": "same"}]},
    {"remove": [], "update": [{"id": "e0", "statement": ""}], "merge": []},
])
def test_invalid_delta_never_mutates_state(delta):
    s = evidence_state()
    before = copy.deepcopy(s.evidences)
    with pytest.raises((ValueError, KeyError)):
        apply_cleanup_delta(s, delta)
    assert s.evidences == before


def test_budget_uses_model_visible_state_not_source_metadata():
    state = evidence_state()
    for item in state.evidences.values():
        item["tool_calls"][0]["workspace_path"] = "artifact.json"
        item["tool_calls"][0]["record_sets"] = [{"large": "y" * 12000}]
    # Large provenance fields stay internal; only bounded artifact pointers
    # are projected into the 32-kB model-visible evidence budget.
    state._check_budget(state.evidences)
    assert len(json.dumps(state.model_snapshot())) < 32000
    assert all("large" not in str(value)
               for value in state.model_snapshot().get("source_artifacts", {}).values())


def test_conversation_history_for_cleanup_keeps_only_dialogue():
    history = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "Earlier topic"},
        {"role": "assistant", "content": "Old result"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "t"}]},
        {"role": "tool", "content": "raw", "tool_call_id": "t"},
        {"role": "user", "content": "[cli-agent evidence state: injected]"},
        {"role": "user", "content": "Externer Referenzkontext für die nachfolgende Benutzeranfrage."},
    ]
    assert conversation_history_for_cleanup(history, "New topic") == [
        {"role": "user", "content": "Earlier topic"},
        {"role": "assistant", "content": "Old result"},
        {"role": "user", "content": "New topic"},
    ]


def cleanup_setup(reply, *, size_pressure=False):
    """Populate real registered sources/findings and use the native capability."""
    requests = []

    class Model:
        async def chat(self, *, messages, tools):
            requests.append(copy.deepcopy(messages))
            assert tools == []
            if isinstance(reply, BaseException):
                raise reply
            return {"content": reply}

    state = ProductEvidenceSession()
    for i in range(24 if size_pressure else 4):
        ref = state.register_result(f"call-{i}", tool_name="sensor__read", content=f"Reading {i}")
        state.add_evidence({"id": f"e{i}", "type": "observation",
                            "statement": f"Reading {i}: " + "x" * 1000, "source_refs": [ref]})
    agent = SimpleNamespace(_evidence_state=state, model_client=Model(),
                            history=[{"role": "user", "content": "Previous topic"},
                                     {"role": "assistant", "content": "Earlier answer"}])
    reset_cleanup_tracking(agent, "Current question")
    _, capability = evidence_capabilities(SimpleNamespace(agent=agent, phase="main", get_tools=state.tool_definitions))
    return agent, capability, requests


@pytest.mark.asyncio
async def test_cleanup_cadence_history_and_diagnostics():
    agent, capability, requests = cleanup_setup(
        '```json\n{"remove":[{"id":"e3","reason":"duplicate"}],"update":[],"merge":[]}\n```')
    ctx = SimpleNamespace(model=None, run_id="cleanup-test")
    capability._completed_results = 9
    await capability.project_registered_request(ctx, [])
    assert not requests
    capability._completed_results = 10
    await capability.project_registered_request(ctx, [])
    assert len(requests) == 1
    assert "e3" not in agent._evidence_state.evidences
    assert [item["content"] for item in json.loads(requests[0][1]["content"])["conversation_history"]] == [
        "Previous topic", "Earlier answer", "Current question"]
    run = agent._cleanup_runs[0]
    assert run["messages"][:2] == requests[0]
    assert run["processing_result"]["status"] == "applied"
    assert run["processing_result"]["evidences_before"] == 4
    assert run["processing_result"]["evidences_after"] == 3
    await capability.project_registered_request(ctx, [])
    assert len(requests) == 1
    reset_cleanup_tracking(agent, "New task")
    assert agent._cleanup_runs == []
    assert agent._evidence_validation_runs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["bad JSON", '{"remove":[],"update":[],"merge":[],"unexpected":[]}',
                                    '{"remove":[{"id":"unknown","reason":"duplicate"}],"update":[],"merge":[]}'])
async def test_cleanup_invalid_output_is_atomic_and_diagnostic(reply):
    agent, capability, requests = cleanup_setup(reply)
    capability._completed_results = 10
    before = agent._evidence_state.snapshot()
    await capability.project_registered_request(SimpleNamespace(model=None, run_id="cleanup-test"), [])
    assert len(requests) == 1
    assert agent._evidence_state.snapshot() == before
    assert agent._cleanup_runs[0]["processing_result"]["status"] == "rejected"


@pytest.mark.asyncio
async def test_cleanup_size_pressure_runs_before_ten_calls():
    agent, capability, requests = cleanup_setup('{"remove":[],"update":[],"merge":[]}', size_pressure=True)
    await capability.project_registered_request(SimpleNamespace(model=None, run_id="cleanup-test"), [])
    assert len(requests) == 1
    assert agent._cleanup_runs[0]["processing_result"]["status"] == "unchanged"


@pytest.mark.asyncio
async def test_cleanup_cancellation_records_terminal_status_and_propagates():
    agent, capability, requests = cleanup_setup(asyncio.CancelledError())
    capability._completed_results = 10
    before = agent._evidence_state.snapshot()
    with pytest.raises(asyncio.CancelledError):
        await capability.project_registered_request(SimpleNamespace(model=None, run_id="cleanup-test"), [])
    assert agent._evidence_state.snapshot() == before
    assert agent._cleanup_runs[0]["processing_result"]["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("delta", [
    {"remove": [{"id": "e0", "reason": "duplicate"}], "update": [], "merge": []},
    {"remove": [], "update": [{"id": "e0", "statement": "changed"}], "merge": []},
    {"remove": [], "update": [], "merge": [
        {"target_id": "e0", "source_ids": ["e1"], "statement": "merged"}]},
    {"remove": [], "update": [], "merge": [
        {"target_id": "e1", "source_ids": ["e0"], "statement": "merged"}]},
])
async def test_protected_finding_cannot_participate_in_cleanup(delta):
    agent, capability, requests = cleanup_setup(json.dumps(delta))
    state = agent._evidence_state
    state.sync_evidence_sources()
    state.protect_evidences([state.evidence_source_refs["e0"]])
    original = copy.deepcopy(state.evidences)
    capability._completed_results = 10
    await capability.project_registered_request(SimpleNamespace(model=None, run_id="protected"), [])
    assert state.evidences == original
    assert json.loads(requests[0][1]["content"])["evidence_state"]["protected_evidence_ids"] == ["e0"]
    assert agent._cleanup_runs[0]["processing_result"]["status"] == "rejected"
