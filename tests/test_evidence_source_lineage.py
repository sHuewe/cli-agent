"""Source lineage is backend metadata, not a model-selected evidence field."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from cli_agent.capabilities import EvidenceSession
from cli_agent.data.source_lineage import data_source_lineage
from cli_agent.evidence.core import EvidenceInputError
from cli_agent.evidence.validation import build_validation_payload
from cli_agent.state.product_evidence import ProductEvidenceSession
from cli_agent.state.sub_run_evidence import prepare_delegated_evidence, promote_delegated_evidence
from evidence_test_support import invoke_evidence


def add_finding(state, ref, evidence_id="finding"):
    state.add_evidence({"id": evidence_id, "type": "calculation", "statement": "Mean temperature is 21 °C",
                        "source_refs": [ref]})
    return state.evidences[evidence_id]


def test_generic_lineage_deduplicates_transitive_sources_and_keeps_direct_citations():
    state = EvidenceSession()
    root = state.register_result("root", tool_name="sensor", content='{"signal":"temperature","unit":"°C"}')
    parents = [root]
    parameters = {"columns": ["temperature"]}
    selected = state.register_result("select", tool_name="select", content="rows", parent_source_refs=parents,
                                     operation_parameters=parameters)
    # Caller-owned mutable objects cannot change registered provenance.
    parents.clear()
    parameters["columns"].append("power")
    mean = state.register_result("mean", tool_name="mean", content='{"mean":21}',
                                 parent_source_refs=[selected, root], operation_parameters={"column": "temperature"})
    record = add_finding(state, mean)
    payload, _, sources, _ = build_validation_payload(state, record)
    assert [s["source_ref"] for s in sources] == [mean, selected, root]
    assert sources[0]["parent_source_refs"] == [selected, root]
    assert sources[1]["operation_parameters"] == {"columns": ["temperature"]}
    assert sources[1]["lineage_ancestor"] is True
    assert sources[2]["lineage_ancestor"] is True
    assert "temperature" in payload and "°C" in payload
    assert state.model_snapshot()["evidences"][0]["source_refs"] == [mean]
    assert not state.compacted
    assert state.get_source_snapshot(mean)["operation_parameters"] == {"column": "temperature"}


def test_lineage_requires_known_distinct_parents_and_bounded_parameters():
    state = EvidenceSession()
    ref = state.register_result("root", tool_name="root", content="input")
    for parents, parameters in [(["S999"], {}), ([ref, ref], {}), ([ref], {"large": "a" * 8193})]:
        with pytest.raises(EvidenceInputError, match="lineage"):
            state.register_result("bad", tool_name="derive", parent_source_refs=parents,
                                  operation_parameters=parameters)
    assert list(state.tool_results) == ["root"]
    assert state.register_result("good", tool_name="derive", parent_source_refs=[ref]) == "S2"


def test_unavailable_ancestor_and_corrupt_cycle_fail_closed():
    state = EvidenceSession()
    first = state.register_result("first", tool_name="read", content="input")
    second = state.register_result("second", tool_name="aggregate", content="result", parent_source_refs=[first])
    record = add_finding(state, second)
    state.source_payloads.pop("first")
    with pytest.raises(EvidenceInputError, match="snapshot unavailable"):
        build_validation_payload(state, record)
    state.source_payloads["first"] = "input"
    state.tool_results["first"]["parent_source_refs"] = [second]
    with pytest.raises(EvidenceInputError, match="Cyclic"):
        build_validation_payload(state, record)
    del state.tool_results["first"]
    with pytest.raises(EvidenceInputError, match="unavailable"):
        build_validation_payload(state, record)


def test_cited_context_ancestor_survives_task_reset_and_eviction(monkeypatch):
    state = EvidenceSession()
    root = state.register_context("sdk", "sensor metadata", {"unit": "°C"})
    derived = state.register_result("result", tool_name="aggregate", content="21", parent_source_refs=[root])
    record = add_finding(state, derived)
    state.begin_task()
    monkeypatch.setattr("cli_agent.evidence.core.MAX_SOURCE_CALLS", 3)
    state.register_result("unused", tool_name="other", content="unrelated")
    state.register_context("sdk", "other", "new")
    assert [s["source_ref"] for s in build_validation_payload(state, record)[2]] == [derived, root]
    assert "unused" not in state.tool_results
    assert "result" not in state.compacted  # task reset does not compact history


def artifact(state, call_id, path):
    return state._register_result(call_id, tool_name="sensor__read", content='{"signal":"temperature","unit":"°C"}',
                                  metadata={"workspace_path": path})


def test_data_lineage_uses_only_registered_authorized_inputs_and_trusted_route():
    state = ProductEvidenceSession()
    path = ".cli-agent/mcp-data-session/temperature.json"
    ref = artifact(state, "sensor", path)
    other = artifact(state, "other", ".cli-agent/mcp-data-session/other.json")
    builtin = SimpleNamespace(name="data", built_in=True)
    external = SimpleNamespace(name="data", built_in=False)
    args = {"sources": [{"path": path, "alias": "temperature", "records_path": "/readings"},
                        {"path": path, "alias": "second", "value_column": "other"},
                        {"path": state.tool_results["other"]["workspace_path"], "alias": "third"}]}
    assert data_source_lineage(state, external, "join_data", args) == {}
    lineage = data_source_lineage(state, builtin, "join_data", args, permitted_artifacts={path})
    assert lineage["parent_source_refs"] == [ref]
    assert lineage["lineage_complete"] is False
    assert lineage["operation_parameters"]["inputs"] == [
        {"source_ref": ref, "json_pointer": "/readings", "alias": "temperature",
         "time_column": "timestamp", "value_column": "value"},
        {"source_ref": ref, "json_pointer": None, "alias": "second",
         "time_column": "timestamp", "value_column": "other"},
        {"source_ref": None, "json_pointer": None, "alias": "third",
         "time_column": "timestamp", "value_column": "value"},
    ]
    assert path not in json.dumps(lineage) and other not in json.dumps(lineage)
    assert data_source_lineage(state, builtin, "join_data", args)["parent_source_refs"] == [ref, other]
    assert data_source_lineage(state, builtin, "join_data", args)["lineage_complete"] is True
    # An ambiguous source or unknown file must not be assigned a guessed parent.
    artifact(state, "duplicate", path)
    lineage = data_source_lineage(state, builtin, "describe_data", {"path": path})
    assert lineage["parent_source_refs"] == []
    assert lineage["lineage_complete"] is False


def test_delegation_transfers_lineage_snapshots_without_granting_ancestor_artifacts():
    parent = ProductEvidenceSession()
    path = ".cli-agent/mcp-data-session/input.json"
    root = artifact(parent, "input", path)
    unrelated = artifact(parent, "unrelated", ".cli-agent/mcp-data-session/unrelated.json")
    derived = parent.register_result("mean", tool_name="mean", content="21 " * 2000, parent_source_refs=[root])
    add_finding(parent, derived)
    delegated = prepare_delegated_evidence(parent, ["finding"])
    local = delegated.local
    assert "input" in local.source_payloads and "unrelated" not in local.source_payloads
    assert path not in delegated.artifact_refs
    assert unrelated not in delegated.context["source_artifacts"]
    assert root in parent.model_snapshot()["source_artifacts"]
    assert root not in delegated.context["source_artifacts"]
    assert root not in local.model_snapshot().get("source_artifacts", {})
    assert [s["source_ref"] for s in build_validation_payload(local, local.evidences["finding"])[2]] == [derived, root]
    child_path = ".cli-agent/mcp-data-session/child.json"
    intermediate = local.register_result("intermediate", tool_name="select",
                                         content="21 " * 2000, parent_source_refs=[derived],
                                         artifact_metadata={"workspace_path": child_path})
    # The actual dispatcher adds the new output to the same mutable scope.
    delegated.artifact_refs.add(child_path)
    child = local.register_result("child", tool_name="calculate", content="21 " * 2000, parent_source_refs=[intermediate])
    add_finding(local, child, "child-finding")
    assert local.compacted == {"intermediate", "child"}
    with pytest.raises(EvidenceInputError, match="unavailable"):
        local.recall_source(root)
    assert local.recall_source(intermediate)["content"] == "21 " * 2000
    assert local.model_snapshot()["source_artifacts"] == {intermediate: {"workspace_path": child_path}}
    result = {"status": "completed", "evidence_ids": ["child-finding"]}
    promote_delegated_evidence(parent, local, "run-1", result)
    assert [s["source_ref"] for s in build_validation_payload(parent, parent.evidences["child-finding"])[2]] == [
        child, intermediate, derived, root]
    assert parent.compacted == {"mean", "intermediate", "child"}
    assert parent.model_snapshot()["source_artifacts"] == {
        root: {"workspace_path": path}, intermediate: {"workspace_path": child_path}}



def test_validation_lineage_limit_does_not_silently_truncate():
    state = EvidenceSession()
    ref = state.register_result("root", tool_name="read", content="input")
    for i in range(64):
        ref = state.register_result(f"step-{i}", tool_name="derive", content="result", parent_source_refs=[ref])
    record = add_finding(state, ref)
    with pytest.raises(EvidenceInputError, match="validation source limit"):
        build_validation_payload(state, record)



def test_transitive_compaction_preserves_snapshots_context_and_unrelated_results():
    state = ProductEvidenceSession()
    context = state.register_context("sdk", "sensor", {"unit": "°C"})
    root = state.register_result("read", tool_name="sensor", content="sensor output" * 500,
                                 parent_source_refs=[context],
                                 artifact_metadata={"workspace_path": ".cli-agent/data/root.json", "records_path": "/rows"})
    unused = state.register_result("unused", tool_name="other", content="unrelated")
    mean = state.register_result("mean", tool_name="mean", content="mean output",
                                 parent_source_refs=[root])
    original = [
        {"role": "user", "content": "Calculate mean temperature"},
        *[message for key, name, content in (
            ("read", "sensor", "sensor output" * 500), ("unused", "other", "unrelated"),
            ("mean", "mean", "mean output")) for message in (
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": key, "type": "function", "function": {"name": name, "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": key, "content": content})],
    ]
    snapshots = copy.deepcopy(state.source_payloads)
    canonical = copy.deepcopy(original)
    add_finding(state, mean)
    assert state.compacted == {"read"}
    assert state.source_payloads == snapshots
    state.sync_evidence_sources()
    projection = state.project(original)
    assert original == canonical
    returns = {m["tool_call_id"]: m["content"] for m in projection if m["role"] == "tool"}
    assert list(returns) == ["read", "unused", "mean"]
    for key, ref in [("read", root)]:
        assert json.loads(returns[key]) == {
            "source_ref": ref, "status": "success", "compacted": True,
            "evidence_refs": ["E1"], "retrievable": True,
        }
    assert returns["mean"] == f'[Quelle {mean}: mean]\n' + '{"evidence_refs": ["E1"]}\nmean output'
    assert "unrelated" in returns["unused"]
    assert state.model_snapshot()["source_artifacts"] == {
        root: {"workspace_path": ".cli-agent/data/root.json", "records_path": "/rows"}}
    assert [s["source_ref"] for s in build_validation_payload(state, state.evidences["finding"])[2]] == [
        mean, root, context]
    assert unused not in state.model_snapshot()["source_artifacts"]


@pytest.mark.parametrize("status", ["supported", "contradicted"])
def test_transitive_compaction_only_committed_after_acceptance(status):
    state = ProductEvidenceSession()
    root = state.register_result("read", tool_name="sensor", content="temperature" * 600)
    mean = state.register_result("mean", tool_name="mean", content="21", parent_source_refs=[root])

    class Validator:
        async def chat(self, *, messages, tools):
            # The preview must not modify live compaction while validating.
            assert not state.compacted
            return {"content": json.dumps({"status": status, "reason": "checked source"})}

    agent = SimpleNamespace(_evidence_validation_enabled=True, model_client=Validator())
    args = {"id": "finding", "type": "calculation", "statement": "Mean: 21 °C", "source_refs": [mean]}
    result = asyncio.run(invoke_evidence(agent, state, "add_evidence", args))
    assert result["validation_status"] == status
    assert state.compacted == ({"read"} if status == "supported" else set())


def test_user_edit_releases_ancestors_except_those_of_unchanged_findings():
    state = ProductEvidenceSession()
    root = state.register_result("read", tool_name="sensor", content="input" * 1100)
    intermediate = state.register_result("select", tool_name="select", content="selected" * 700, parent_source_refs=[root])
    mean = state.register_result("mean", tool_name="mean", content="21" * 3000, parent_source_refs=[intermediate])
    alternative = state.register_result("other", tool_name="other", content="22" * 3000, parent_source_refs=[root])
    add_finding(state, mean)
    add_finding(state, alternative, "other")
    before = copy.deepcopy(state.evidences)
    state.set_user_evidence({"id": "finding", "type": "calculation",
                             "statement": "User correction", "source_refs": []}, create=False)
    state.release_changed_evidence_sources(before)
    assert state.compacted == {"read", "other"}
