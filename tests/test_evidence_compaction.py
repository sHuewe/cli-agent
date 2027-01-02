"""Lineage-aware soft budget compaction (no LLM cleanup or lost sources)."""
import copy
import json
from types import SimpleNamespace

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from cli_agent.evidence.capability import EvidenceCapability, GET_SOURCE_TOOL_NAME, EvidenceSession
from cli_agent.evidence.compaction import EvidenceCompactionConfig
from cli_agent.state.product_evidence import ProductEvidenceSession
from cli_agent.state.sub_run_evidence import prepare_delegated_evidence
from cli_agent.evidence.validation import build_validation_payload


def settings(budget, recent=1, immediate=5120):
    return EvidenceCompactionConfig(immediate, budget, recent)


def source(state, key, *, length=3000, parents=None, **options):
    payload = key + ":" + "x" * length
    ref = state.register_result(key, tool_name="read", content=payload,
                                parent_source_refs=parents, **options)
    return ref, ToolReturnPart("read", payload, tool_call_id=key)


def save(state, ref, name="finding"):
    state.add_evidence({"id": name, "statement": "A finding", "source_refs": [ref]})
    state.sync_evidence_sources()


def projection_returns(messages):
    return {part.tool_call_id: part.content for message in messages if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, ToolReturnPart)}


async def request(state, parts, *, available=True):
    # The actual host request path performs compaction; previews do not.
    messages = [ModelRequest(parts=parts)]
    capability = EvidenceCapability(session=state, registered_sources=True, cleanup_enabled=False,
                                    tool_filter=lambda *_: available)
    before = copy.deepcopy(messages)
    projected = await capability.project_registered_request(SimpleNamespace(run_id="test"), messages)
    assert messages == before
    return projection_returns(projected)


@pytest.mark.asyncio
async def test_budget_prefers_lineage_parents_and_preserves_leaves_and_artifact_pointers():
    state = ProductEvidenceSession(compaction=settings(10500, recent=2))
    other, old = source(state, "older-cited", length=2000)
    save(state, other)
    root, raw = source(state, "root", length=3500, artifact_metadata={
        "workspace_path": ".cli-agent/mcp-data-test/r-root.json", "records_path": "/points",
    })
    intermediate, selected = source(state, "selected", length=3500, parents=[root])
    leaf, result = source(state, "result", length=3500, parents=[intermediate])
    branch, alternative = source(state, "alternative", length=3500, parents=[root])
    parts = [old, raw, selected, result, alternative]
    cap = EvidenceCapability(session=state, registered_sources=True)
    cap.project_registered_preview([ModelRequest(parts=parts)])
    assert not state.compacted  # UI/diagnostic previews must be read-only.

    returns = await request(state, parts)
    assert state.compacted == {"root", "selected"}
    for key, ref in [("root", root), ("selected", intermediate)]:
        assert returns[key] == {"source_ref": ref, "status": "success", "compacted": True,
                                "evidence_refs": [], "retrievable": True}
    assert isinstance(returns["older-cited"], str)
    assert isinstance(returns["result"], str) and isinstance(returns["alternative"], str)
    catalog = state.compacted_source_catalog()
    assert catalog[root]["workspace_path"] == ".cli-agent/mcp-data-test/r-root.json"
    assert catalog[root]["records_path"] == "/points"
    assert catalog[intermediate]["parent_source_refs"] == [root]
    assert state.recall_source(root)["content"] == raw.content
    assert state.evidences.keys() == {"finding"}
    save(state, leaf, "result")
    _, _, sources, _ = build_validation_payload(state, state.evidences["result"])
    assert [item["source_ref"] for item in sources] == [leaf, intermediate, root]
    assert state.get_source_snapshot(branch)["content"] == alternative.content


@pytest.mark.asyncio
async def test_budget_compacts_lineage_before_older_cited_result_then_uses_cited_fallback():
    state = ProductEvidenceSession(compaction=settings(5000))
    cited, old = source(state, "older-cited")
    save(state, cited)
    root, parent = source(state, "root")
    _, result = source(state, "result", length=1000, parents=[root])
    parts = [old, parent, result]
    await request(state, parts)
    assert state.compacted == {"root"}
    state.compaction = settings(1900)
    await request(state, parts)
    assert state.compacted == {"root", "older-cited"}
    assert "result" not in state.compacted


@pytest.mark.asyncio
async def test_budget_never_hides_unrelated_failed_missing_or_recent_sources():
    state = ProductEvidenceSession(compaction=settings(1))
    unrelated, unlinked = source(state, "not-linked")
    root, parent = source(state, "missing-payload")
    state.source_payloads.pop("missing-payload")
    failed, bad = source(state, "failed", sandbox_exit_code=1)
    incomplete, incomplete_parent = source(state, "incomplete-parent")
    _, incomplete_result = source(state, "incomplete-result", parents=[incomplete], lineage_complete=False)
    _, child = source(state, "child", parents=[root, failed])
    recent, last = source(state, "recent")
    save(state, recent)
    returns = await request(state, [unlinked, parent, bad, incomplete_parent, incomplete_result, child, last])
    assert not state.compacted
    assert all(isinstance(value, str) for value in returns.values())
    assert unrelated != failed


@pytest.mark.asyncio
async def test_budget_does_not_compact_tiny_sources_or_overflow_the_catalog(monkeypatch):
    state = ProductEvidenceSession(compaction=settings(1))
    short, tiny = source(state, "short", length=1)
    root, raw = source(state, "root")
    _, result = source(state, "result", parents=[short, root])
    monkeypatch.setattr("cli_agent.evidence.core.MAX_SOURCE_CATALOG_BYTES", 10)
    await request(state, [tiny, raw, result])
    assert not state.compacted
    monkeypatch.setattr("cli_agent.evidence.core.MAX_SOURCE_CATALOG_BYTES", 16384)
    await request(state, [tiny, raw, result])
    assert state.compacted == {"root"}


@pytest.mark.asyncio
async def test_budget_protects_recent_recall_then_compacts_old_recall_without_new_finding():
    state = ProductEvidenceSession(compaction=settings(1000, recent=1))
    root, raw = source(state, "root")
    _, result = source(state, "result", length=200, parents=[root])
    await request(state, [raw, result])
    assert state.compacted == {"root"}
    recalled = ToolReturnPart(GET_SOURCE_TOOL_NAME, state.recall_source(root, recall_call_id="recall"),
                              tool_call_id="recall")
    returns = await request(state, [raw, result, recalled])
    assert returns["recall"]["content"] == raw.content
    assert "recall" not in state.compacted
    _, last = source(state, "last", length=200)
    returns = await request(state, [raw, result, recalled, last])
    assert returns["recall"]["compacted"] is True
    assert state.compacted == {"root", "recall"}
    assert state.recall_source(root)["content"] == raw.content


@pytest.mark.asyncio
async def test_budget_disabled_and_recall_policy_preserves_original_results():
    state = ProductEvidenceSession(compaction=settings(0))
    root, raw = source(state, "root")
    _, result = source(state, "result", parents=[root])
    assert (await request(state, [raw, result]))["root"].endswith(raw.content)
    assert not state.compacted
    state.compaction = settings(1)
    assert (await request(state, [raw, result], available=False))["root"].endswith(raw.content)
    assert not state.compacted
    assert (await request(state, [raw, result]))["root"]["compacted"] is True
    assert (await request(state, [raw, result], available=False))["root"].endswith(raw.content)


@pytest.mark.asyncio
async def test_only_verified_active_artifact_metadata_in_catalog_and_child_inherits_settings():
    state = ProductEvidenceSession(compaction=settings(1))
    root, raw = source(state, "root", artifact_metadata={
        "workspace_path": ".cli-agent/mcp-data-test/r-root.json", "records_path": "/points",
    })
    untrusted, fake = source(state, "fake")
    fake.content = json.dumps({"workspace_path": "private", "data": "x" * 3000})
    _, result = source(state, "result", parents=[root, untrusted])
    await request(state, [raw, fake, result])
    assert "workspace_path" not in state.compacted_source_catalog()[untrusted]
    assert state.compacted_source_catalog()[root]["records_path"] == "/points"
    local = prepare_delegated_evidence(state, []).local
    assert local.compaction == state.compaction
    await request(local, [raw, fake, result])
    assert not local.compacted_source_catalog()
    state.expire_artifact_source(state.tool_results["root"])
    assert "workspace_path" not in state.compacted_source_catalog()[root]


def test_configured_immediate_threshold_is_independent_of_budget():
    state = ProductEvidenceSession(compaction=settings(0, immediate=1000))
    first, _ = source(state, "small", length=500)
    second, _ = source(state, "big", length=1200)
    save(state, first)
    save(state, second, "other")
    assert state.compacted == {"big"}


@pytest.mark.asyncio
async def test_standalone_native_request_also_applies_budget_without_mutating_history():
    state = EvidenceSession(compaction=settings(1000))

    def read():
        return "raw:" + "x" * 2000

    def next_read():
        return "next"

    stage = 0

    def model(messages, _):
        nonlocal stage
        stage += 1
        returns = projection_returns(messages)
        if stage == 1:
            return ModelResponse(parts=[ToolCallPart("read", {}, "read-call")])
        if stage == 2:
            assert isinstance(returns["read-call"], list) or "raw:" in str(returns["read-call"])
            return ModelResponse(parts=[ToolCallPart("agent__add_evidence", {
                "id": "fact", "statement": "Read raw", "source_refs": ["S1"],
            }, "save")])
        if stage == 3:
            assert "raw:" in str(returns["read-call"])
            return ModelResponse(parts=[ToolCallPart("next_read", {}, "next-call")])
        assert returns["read-call"]["compacted"] is True
        return ModelResponse(parts=[TextPart("done")])

    agent = Agent(FunctionModel(model), tools=[read, next_read],
                  capabilities=[EvidenceCapability(session=state, cleanup_enabled=False)])
    result = await agent.run("Read")
    assert result.output == "done"
    assert projection_returns(result.all_messages())["read-call"] == read()
    assert state.recall_source("S1")["content"] == read()


@pytest.mark.asyncio
async def test_unregistered_tool_return_counts_toward_budget_but_stays_visible():
    state = ProductEvidenceSession(compaction=settings(5000, recent=1))
    root, raw = source(state, "root", length=2000)
    _, result = source(state, "result", length=1000, parents=[root])
    not_registered = ToolReturnPart("unregistered", "data" * 1000, tool_call_id="unregistered")
    await request(state, [raw, result])
    assert not state.compacted
    returns = await request(state, [raw, result, not_registered])
    assert returns["root"]["compacted"] is True
    assert returns["unregistered"] == not_registered.content
