"""Grounding gate and context sources: deterministic regression tests."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from cli_agent.context.source_references import reference_context_catalog
from cli_agent.state.product_evidence import ProductEvidenceSession
from cli_agent.evidence.core import EvidenceInputError
from evidence_test_support import invoke_evidence


def test_context_sources_are_stable_and_not_compacted():
    state = ProductEvidenceSession()
    payload = {"local_reference_file": {"workspace_path": "ratings.csv", "content": "Schmidt,1134"}}
    catalog = reference_context_catalog(state, payload)
    ref = catalog[0]["source_ref"]
    assert ref == "C1"
    assert reference_context_catalog(state, payload)[0]["source_ref"] == ref
    tool = state.register_result("call-1", tool_name="matches", content="Schmidt lost two matches")
    state.add_evidence({"id": "finding", "type": "observation",
                        "statement": "Schmidt lost two matches", "source_refs": [ref, tool]})
    assert state.compacted == {"call-1"}
    assert state.model_snapshot()["evidences"][0]["source_refs"] == [ref, tool]
    assert payload["local_reference_file"]["content"] == "Schmidt,1134"


class Validator:
    def __init__(self, status, requests):
        self.status = status
        self.requests = requests

    async def chat(self, *, messages, tools):
        self.requests.append((messages, tools))
        return {"content": json.dumps({"status": self.status, "reason": "checked source"})}


def test_rejected_proposal_never_compacts_and_validator_has_full_skill():
    state = ProductEvidenceSession()
    context = state.register_context("file", "ratings", "Schmidt,1134")
    tool = state.register_result("match", tool_name="matches", content="Schmidt played twice")
    requests = []
    agent = SimpleNamespace(_evidence_validation_enabled=True,
                            model_client=Validator("contradicted", requests),
                            _skills=SimpleNamespace(active={"tt": "Full domain rules"}))
    args = {"id": "finding", "type": "observation", "statement": "Schmidt 1314",
            "source_refs": [context, tool]}
    result = asyncio.run(invoke_evidence(agent, state, "add_evidence", args))
    assert result["validation_status"] == "contradicted"
    assert result["status"] == "rejected"
    assert state.evidences == {}
    assert state.compacted == set()
    messages, tools = requests[0]
    assert tools == []
    payload = json.loads(messages[1]["content"])
    assert payload["active_skill_knowledge"] == {"tt": "Full domain rules"}
    assert [entry["source_ref"] for entry in payload["sources"]] == [context, tool]
    assert "1134" in payload["sources"][0]["content"]


def test_supported_proposal_and_unavailable_source():
    state = ProductEvidenceSession()
    ref = state.register_context("sdk", "ratings", {"Schmidt": 1134})
    agent = SimpleNamespace(_evidence_validation_enabled=True,
                            model_client=Validator("supported", []))
    args = {"id": "finding", "type": "calculation", "statement": "Schmidt rating 1134",
            "source_refs": [ref]}
    assert asyncio.run(invoke_evidence(agent, state, "add_evidence", args))["validation_status"] == "supported"
    assert not state.compacted
    state.source_payloads.clear()
    result = asyncio.run(invoke_evidence(agent, state, "update_evidence",
                                         {"id": "finding", "statement": "Different claim"}))
    assert result["status"] == "error"
    assert "snapshot unavailable" in result["reason"]
    assert state.evidences["finding"]["statement"] == args["statement"]



def test_evidence_sources_have_stable_versions_and_json_projection():
    state = ProductEvidenceSession()
    ref = state.register_context("file", "ratings", "Schmidt 1134")
    state.add_evidence({"id": "first", "type": "observation",
                        "statement": "A finding", "source_refs": [ref]})
    state.sync_evidence_sources()
    derived = state.evidence_source_refs["first"]
    assert derived == "E1"
    projected = state.project([])
    assert json.loads(projected[-1]["content"].split("\n", 1)[1]) == state.model_snapshot()
    with pytest.raises(EvidenceInputError, match="cannot support itself"):
        state.update_evidence({"id": "first", "source_refs": [derived]})
    state.add_evidence({"id": "second", "type": "observation",
                        "statement": "A derived finding", "source_refs": [derived]})
    state.sync_evidence_sources()
    assert state.evidence_source_refs["first"] == derived
    assert state.compacted == set()



def test_context_aliases_survive_task_reset_and_source_eviction(monkeypatch):
    state = ProductEvidenceSession()
    assert state.register_context("file", "ratings", "first version") == "C1"
    assert state.register_context("file", "ratings", "second version") == "C2"
    assert state.register_result("tool-call", tool_name="matches") == "S1"
    state.begin_task()
    assert not any(source.get("source_kind") == "context"
                   for source in state.tool_results.values())
    assert state.register_context("file", "ratings", "first version") == "C1"
    assert state.register_context("file", "other", "first version") == "C3"

    # Force eviction of an uncited inactive snapshot; its alias is retained.
    monkeypatch.setattr("cli_agent.evidence.core.MAX_SOURCE_CALLS", 3)
    state.active_context_refs.clear()
    assert state.register_context("file", "new", "fourth version") == "C4"
    assert state.register_context("file", "ratings", "second version") == "C2"
    assert state.register_context("file", "different", "value") == "C5"


def test_evidence_revision_allocates_new_alias_and_preserves_old_version():
    state = ProductEvidenceSession()
    ref = state.register_context("file", "ratings", "data")
    state.add_evidence({"id": "first", "type": "observation",
                        "statement": "first version", "source_refs": [ref]})
    state.sync_evidence_sources()
    assert state.evidence_source_refs["first"] == "E1"
    state.add_evidence({"id": "second", "type": "observation",
                        "statement": "derived finding", "source_refs": ["E1"]})
    state.update_evidence({"id": "first", "statement": "second version"})
    state.sync_evidence_sources()
    assert state.evidence_source_refs == {"first": "E2", "second": "E3"}
    assert state.evidences["second"]["tool_calls"][0]["source_ref"] == "E1"
    state.update_evidence({"id": "first", "statement": "first version"})
    state.sync_evidence_sources()
    assert state.evidence_source_refs["first"] == "E1"
    assert state.evidence_source_refs["second"] == "E3"
    assert state.compacted == set()


class SequenceValidator:
    model = "test-validator"

    def __init__(self, replies, requests):
        self.replies = iter(replies)
        self.requests = requests
        self.last_usage = None

    async def chat(self, *, messages, tools):
        self.requests.append((messages, tools))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        self.last_usage = SimpleNamespace(input_tokens=20, output_tokens=5, total_tokens=25)
        return {"content": reply}


@pytest.mark.parametrize("first_reply", ["not JSON", RuntimeError("provider failed")])
def test_validator_retries_technical_errors_only_and_records_attempts(first_reply):
    state = ProductEvidenceSession()
    ref = state.register_context("file", "ratings", "Schmidt 1134")
    requests, events = [], []

    async def event(kind, payload):
        events.append((kind, payload))

    agent = SimpleNamespace(_evidence_validation_enabled=True, _sdk_event_reporting=True,
                            event_callback=event, model_client=SequenceValidator(
                                [first_reply, '{"status":"supported","reason":"checked"}'], requests))
    args = {"id": "finding", "type": "observation", "statement": "Schmidt 1134",
            "source_refs": [ref]}
    assert asyncio.run(invoke_evidence(agent, state, "add_evidence", args))["validation_status"] == "supported"
    assert requests[0] == requests[1]
    assert requests[0][1] == []
    runs = agent._evidence_validation_runs
    assert [r["processing_result"]["status"] for r in runs] == ["technical_error", "supported"]
    assert runs[0]["processing_result"]["will_retry"]
    assert runs[1]["messages"][0:2] == requests[1][0]
    assert runs[1]["usage"]["total_tokens"] == 25
    assert runs[1]["source_refs"] == [ref]
    assert runs[1]["duration_ms"] >= 0
    assert [kind for kind, _ in events] == ["model_started", "model_finished"] * 2
    assert all(p["phase"] == "evidence_validation" for _, p in events)
    assert state.evidences["finding"]["validation_status"] == "supported"
    assert not state.compacted


@pytest.mark.parametrize("replies, expected, count", [
    (['{"status":"contradicted","reason":"wrong value"}'], "contradicted", 1),
    (['{"status":"insufficient_sources","reason":"missing source"}'], "insufficient_sources", 1),
    (["bad JSON", "also bad"], "retry exhausted", 2),
])
def test_validator_no_retry_on_domain_rejection_and_no_commit_on_failure(replies, expected, count):
    state = ProductEvidenceSession()
    ref = state.register_result("call", tool_name="ratings", content="Schmidt 1134")
    requests = []
    agent = SimpleNamespace(_evidence_validation_enabled=True,
                            model_client=SequenceValidator(replies, requests))
    result = asyncio.run(invoke_evidence(agent, state, "add_evidence", {
        "id": "finding", "type": "observation", "statement": "Schmidt 1314",
        "source_refs": [ref],
    }))
    assert result["status"] in {"error", "rejected"}
    assert expected in (result.get("validation_status", "") + result["reason"])
    assert len(requests) == count
    assert not state.evidences
    assert not state.compacted
    assert len(agent._evidence_validation_runs) == count


def test_original_user_messages_are_context_sources_without_changing_role():
    state = ProductEvidenceSession()
    original = "We play A/B and C/D in doubles."
    message = state.user_message_for_model(original, current=True)
    ref = state.current_user_source_ref
    assert ref == "C1"
    assert message == {"role": "user", "content": "[Quelle C1: user_message]\n" + original}
    assert state.user_message_for_model(original) == message
    source = next(iter(state.tool_results.values()))
    assert source["source_kind"] == "context"
    assert source["tool_name"] == "user_message"
    requests = []
    agent = SimpleNamespace(_evidence_validation_enabled=True,
                            model_client=Validator("supported", requests))
    args = {"id": "finding", "type": "calculation",
            "statement": "Conditional on the user's pairing, assuming A/B is D1.",
            "source_refs": [ref]}
    assert asyncio.run(invoke_evidence(agent, state, "add_evidence", args))["validation_status"] == "supported"
    payload = json.loads(requests[0][0][1]["content"])
    assert payload["sources"][0]["source_type"] == "user_message"
    assert json.loads(payload["sources"][0]["content"]) == original
    assert not state.compacted
    assert state.project([message])[0] == message
    state.begin_task()
    assert state.current_user_source_ref is None
    assert state.user_message_for_model(original) == message
    assert state.user_message_for_model("Changed pairing.", current=True)["content"].startswith(
        "[Quelle C2: user_message]")
