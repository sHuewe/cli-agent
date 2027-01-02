"""Regression tests for plan feedback and compact working-memory projection."""
import asyncio
import copy
import json
from types import SimpleNamespace

from cli_agent.state.product_evidence import ProductEvidenceSession


def _plan():
    return {"goal": "Compare phases", "steps": [
        {"id": "s1", "description": "Load data", "status": "in_progress"},
        {"id": "s2", "description": "Compare signals", "status": "pending"},
    ]}


def test_plan_creation_update_and_noop_feedback():
    state = ProductEvidenceSession()
    created = state.update_plan(_plan())
    assert created["status"] == "created"
    assert created["plan"]["steps"][0] == {"id": "s1", "status": "in_progress"}
    ref = state.register_context("knowledge", "data", "Loaded")
    state.add_evidence({"id": "loaded", "type": "observation", "statement": "Loaded", "source_refs": [ref]})
    state.sync_evidence_sources()
    e_ref = state.evidence_source_refs["loaded"]
    updated = state.update_plan({"steps": [{"id": "s1", "status": "completed", "evidence_refs": [e_ref]}]})
    assert updated["status"] == "updated"
    assert updated["changes"] == [{
        "id": "s1", "action": "changed",
        "fields": {"status": {"before": "in_progress", "after": "completed"},
                   "evidence_refs": {"before": None, "after": [e_ref]}},
    }]
    repeated = state.update_plan({"steps": [{"id": "s1", "status": "completed"}]})
    assert repeated["status"] == "unchanged"
    assert "Do not repeat the same call" in repeated["message"]
    added = state.update_plan({"steps": [
        {"id": "s3", "description": "Conclude", "status": "pending"},
    ]})
    assert added["status"] == "updated"
    assert added["changes"][0] == {"id": "s3", "action": "added", "status": "pending"}


def test_compact_projection_retains_internal_provenance():
    state = ProductEvidenceSession()
    state.register_result("opaque-tool-id", tool_name="sensor", artifact_metadata={
        "workspace_path": "mcp-data/abc.json",
        "records_path": "/points", "row_count": 101,
        "columns": ["time", "value"],
    })
    state.add_evidence({"id": "fact", "type": "observation",
                        "statement": "Observed 17 W", "source_refs": ["S1"]})
    original = copy.deepcopy(state.snapshot())
    assert state.model_snapshot() == {"evidences": [{
        "id": "fact", "type": "observation",
        "statement": "Observed 17 W", "source_refs": ["S1"],
        "validation_status": "not_validated",
    }], "source_artifacts": {
        "S1": {"workspace_path": "mcp-data/abc.json", "records_path": "/points"}
    }}
    assert state.snapshot() == original
    state.begin_task()
    assert state.model_snapshot()["evidences"][0]["source_refs"] == ["S1"]
    assert state.evidences["fact"]["tool_calls"][0]["artifact_expired"] is True


def test_plan_feedback_is_model_visible():
    from cli_agent.runtime.product_phase import run_product_phase
    from cli_agent.settings.config import LoggingConfig

    class Model:
        def __init__(self):
            self.calls = 0

        async def chat(self, *, messages, tools):
            self.calls += 1
            if self.calls < 3:
                return {"role": "assistant", "content": "", "tool_calls": [{
                    "id": f"plan-{self.calls}", "type": "function",
                    "function": {"name": "agent__create_plan" if self.calls == 1 else "agent__update_plan", "arguments":
                                 _plan() if self.calls == 1 else {
                                     "steps": [{"id": "s1", "status": "in_progress"}]
                                 }},
                }]}
            return {"role": "assistant", "content": "done"}

    state = ProductEvidenceSession()
    agent = SimpleNamespace(
        _evidence_state=state, model_client=Model(),
        _agui_frontend_tools={}, logging_config=LoggingConfig(),

        _trace_diagnostic=lambda *a, **kw: None,
    )
    messages = [{"role": "system", "content": "rules"}]
    assert asyncio.run(run_product_phase(
        agent, messages=messages, tools=state.tool_definitions(),
        routes={}, enabled_server_names=None, max_tool_calls=4, phase="main",
    )) == "done"
    responses = [json.loads(msg["content"]) for msg in messages
                 if msg.get("role") == "tool"]
    assert [result["status"] for result in responses] == ["created", "unchanged"]
    assert all("plan" in result and "evidences" not in result for result in responses)


def test_model_projection_appends_single_snapshot_after_completed_tool_results():
    state = ProductEvidenceSession()
    state.update_plan(_plan())
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call-1", "type": "function",
            "function": {"name": "sensor", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": "call-1", "content": "result"},
    ]
    original = copy.deepcopy(messages)
    projected = state.project(messages)
    assert projected[:-1] == original
    assert projected[-1]["role"] == "user"
    assert "[cli-agent evidence state:" in projected[-1]["content"]
    assert json.loads(projected[-1]["content"].split("\n", 1)[1]) == state.model_snapshot()
    assert messages == original
    assert sum("[cli-agent evidence state:" in str(msg.get("content", ""))
               for msg in projected) == 1



def test_validation_rejection_tracking_is_task_local_and_preserves_protocol():
    state = ProductEvidenceSession()
    ref = state.register_result("source", tool_name="sensor", content="17 W")
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "source", "function": {"name": "sensor", "arguments": "{}"}},
            {"id": "reject-1", "function": {"name": "agent__add_evidence", "arguments": {}}},
        ]},
        {"role": "tool", "tool_call_id": "source", "content": "17 W"},
        {"role": "tool", "tool_call_id": "reject-1", "content": "first rejection"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "reject-2", "function": {"name": "agent__add_evidence", "arguments": {}}},
            {"id": "other", "function": {"name": "agent__add_evidence", "arguments": {}}},
        ]},
        {"role": "tool", "tool_call_id": "reject-2", "content": "second rejection"},
        {"role": "tool", "tool_call_id": "other", "content": "other rejection"},
    ]
    original = copy.deepcopy(messages)
    state.note_evidence_validation_result("finding", "reject-1")
    projected = state.project(messages)
    assert [m["tool_call_id"] for m in projected if m["role"] == "tool"] == ["source", "reject-1", "reject-2", "other"]
    assert projected[1]["content"] == "[Quelle S1: sensor]\n17 W"
    assert projected[2]["content"] == "first rejection"
    state.note_evidence_validation_result("finding", "reject-2")
    state.note_evidence_validation_result("different", "other")
    projected = state.project(messages)
    assert state.compacted == {"reject-1"}
    assert [m["tool_call_id"] for m in projected if m["role"] == "tool"] == [
        "source", "reject-1", "reject-2", "other",
    ]
    assert [c["id"] for m in projected for c in m.get("tool_calls", [])] == [
        "source", "reject-1", "reject-2", "other",
    ]
    assert next(m["content"] for m in projected if m.get("tool_call_id") == "reject-1") == "Superseded evidence rejection."
    assert state.source_payloads["source"] == "17 W"
    assert state._resolve_refs([ref])[0]["call_id"] == "source"
    assert messages == original
    state.note_evidence_validation_result("finding", None)
    assert state.compacted == {"reject-1", "reject-2"}
    assert state.rejected_evidence_calls == {"different": "other"}
    assert [m["tool_call_id"] for m in state.project(messages) if m["role"] == "tool"] == [
        "source", "reject-1", "reject-2", "other",
    ]
    state.begin_task()
    assert state.rejected_evidence_calls == {}
    assert state.compacted == set()


def test_model_loop_compacts_only_same_id_semantic_rejections_after_revalidation():
    from cli_agent.runtime.product_phase import run_product_phase
    from cli_agent.settings.config import LoggingConfig

    state = ProductEvidenceSession()
    ref = state.register_context("file", "ratings", "Schmidt 1134")
    # Start with a valid finding to exercise the update path too.
    state.add_evidence({"id": "existing", "type": "observation",
                        "statement": "Schmidt 1134", "source_refs": [ref]})
    state.evidences["existing"]["validation_status"] = "supported"
    stages = [
        ("add", "new", "wrong first"),
        ("add", "new", "wrong second"),
        ("add", "different", "wrong unrelated"),
        ("add", "new", "technical failure"),
        ("add", "new", "correct new"),
        ("update", "existing", "wrong revision"),
        ("update", "existing", "correct revision"),
    ]
    verdicts = iter([
        ("contradicted", "first reason"),
        ("insufficient_sources", "second reason"),
        ("contradicted", "unrelated reason"),
        None, None,
        ("supported", "checked new"),
        ("contradicted", "bad revision"),
        ("supported", "checked revision"),
    ])
    projections = []
    observed_states = []

    class Model:
        model = "test-validator"

        async def chat(self, *, messages, tools):
            if not tools:
                verdict = next(verdicts)
                if verdict is None:
                    return {"content": "bad JSON"}
                return {"content": json.dumps({"status": verdict[0], "reason": verdict[1]})}
            projections.append(copy.deepcopy(messages))
            observed_states.append(copy.deepcopy(state.evidences))
            index = len(projections) - 1
            if index == len(stages):
                return {"role": "assistant", "content": "done"}
            operation, evidence_id, statement = stages[index]
            args = {"id": evidence_id, "statement": statement}
            if operation == "add":
                args.update(type="observation", source_refs=[ref])
            return {"role": "assistant", "content": "", "tool_calls": [{
                "id": f"attempt-{index}", "type": "function",
                "function": {"name": f"agent__{operation}_evidence", "arguments": args},
            }]}

    agent = SimpleNamespace(
        _evidence_state=state, _evidence_validation_enabled=True, model_client=Model(),
        _agui_frontend_tools={}, logging_config=LoggingConfig(),
        _trace_diagnostic=lambda *a, **kw: None,
    )
    messages = [{"role": "system", "content": "rules"}]
    assert asyncio.run(run_product_phase(
        agent, messages=messages, tools=state.tool_definitions(),
        routes={}, enabled_server_names=None, max_tool_calls=12, phase="main",
    )) == "done"

    def feedback(index):
        return {m["tool_call_id"]: m["content"] for m in projections[index]
                if m.get("role") == "tool"}

    first = json.loads(feedback(1)["attempt-0"])
    assert first["evidence_id"] == "new"
    assert first["validation_status"] == "contradicted"
    assert first["reason"] == "first reason"
    assert "same id" in first["retry_instruction"]
    assert set(feedback(2)) == {"attempt-0", "attempt-1"}
    assert feedback(2)["attempt-0"] == "Superseded evidence rejection."
    assert json.loads(feedback(2)["attempt-1"])["validation_status"] == "insufficient_sources"
    assert set(feedback(3)) == {"attempt-0", "attempt-1", "attempt-2"}
    assert set(feedback(4)) == {"attempt-0", "attempt-1", "attempt-2", "attempt-3"}
    assert "Technical retry exhausted" in feedback(4)["attempt-3"]
    assert set(feedback(5)) == {"attempt-0", "attempt-1", "attempt-2", "attempt-3", "attempt-4"}
    assert feedback(5)["attempt-1"] == "Superseded evidence rejection."
    assert "new" not in observed_states[4]
    assert observed_states[5]["new"]["validation_status"] == "supported"
    assert observed_states[6]["existing"]["statement"] == "Schmidt 1134"
    assert observed_states[6]["existing"]["validation_status"] == "supported"
    assert feedback(7)["attempt-5"] == "Superseded evidence rejection."
    assert observed_states[7]["existing"]["statement"] == "correct revision"
    assert observed_states[7]["existing"]["validation_status"] == "supported"
    assert state.rejected_evidence_calls == {"different": "attempt-2"}
    assert state.compacted == {"attempt-0", "attempt-1", "attempt-5"}
    assert len([m for m in messages if m.get("role") == "tool"]) == len(stages)
    assert len(agent._evidence_validation_runs) == 8
