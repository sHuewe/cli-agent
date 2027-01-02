"""Bounded source previews, one tool-free expansion, and safe recall."""
import json
from types import SimpleNamespace

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from cli_agent.capabilities import EvidenceCapability, EvidenceSession
from cli_agent.evidence.core import EvidenceInputError, MAX_SOURCE_RECALL_CHARS
from cli_agent.evidence.validation import EvidenceValidationOutput, build_validation_payload
from cli_agent.evidence.source_preview import source_preview
from cli_agent.state.product_evidence import ProductEvidenceSession
from evidence_test_support import invoke_evidence


def data_sources(state):
    rows = [{"temperature_c": i} for i in range(20)]
    raw = json.dumps({"sensor": "temperature", "unit": "°C", "rows": rows,
                      "columns": ["temperature_c", "a", "b", "c", "d", "e"]}, ensure_ascii=False)
    root = state.register_result("raw", tool_name="sensor", content=raw)
    metadata = json.dumps({"workspace_path": "registered.json", "records_path": "/rows",
                           "columns": ["temperature_c"], "sample": list(range(10))})
    meta = state.register_result("metadata", tool_name="metadata_only_sensor", content=metadata,
                                 metadata_only=True)
    result = state.register_result("mean", tool_name="mean", content='{"mean":9.5}',
                                   parent_source_refs=[root, meta],
                                   operation_parameters={"column": "temperature_c"})
    args = {"id": "finding", "type": "calculation", "statement": "Mean is 9.5 °C", "source_refs": [result]}
    return root, meta, result, raw, metadata, args


def test_preview_samples_rows_preserves_metadata_and_direct_content():
    state = EvidenceSession()
    root, meta, result, raw, metadata, args = data_sources(state)
    state.add_evidence(args)
    payload, _, sources, _ = build_validation_payload(state, state.evidences["finding"])
    assert json.loads(payload)["source_expansion_available"]
    assert [s["source_ref"] for s in sources] == [result, root, meta]
    assert sources[0]["content"] == '{"mean":9.5}'
    assert sources[0]["content_mode"] == "full"
    assert sources[1]["content_mode"] == "preview"
    sample = json.loads(sources[1]["content"])
    assert sample["rows"] == [{"temperature_c": i} for i in range(5)]
    assert sample["unit"] == "°C"
    assert len(sample["columns"]) == 6
    assert sources[1]["sampled_arrays"] == [{"json_pointer": "/rows", "total_items": 20, "sampled_items": 5}]
    assert sources[2]["content_mode"] == "metadata"
    assert sources[2]["content"] == metadata
    assert state.get_source_snapshot(root)["content"] == raw


def test_preview_large_unicode_text_and_nested_rows_are_explicitly_bounded():
    data = json.dumps({"nested": {"rows": [{"value": "😀" * 10000}] * 10}}, ensure_ascii=False)
    result = source_preview(data)
    assert result["content_mode"] == "preview"
    assert len(result["content"].encode("utf-8")) <= 4096
    assert result["original_chars"] == len(data)
    assert result["sampled_arrays"] == [{"json_pointer": "/nested/rows", "total_items": 10, "sampled_items": 5}]
    text = "\n".join(f"row {i}" for i in range(10))
    result = source_preview(text)
    assert result["content"].splitlines() == [f"row {i}" for i in range(5)]
    assert result["content_mode"] == "preview"


@pytest.mark.asyncio
async def test_real_product_validator_requests_one_full_ancestor_and_commits():
    state = ProductEvidenceSession()
    root, meta, result, raw, metadata, args = data_sources(state)
    requests = []

    class Validator:
        async def chat(self, *, messages, tools):
            assert not tools and not state.compacted and not state.evidences
            payload = json.loads(messages[1]["content"])
            requests.append(payload)
            if len(requests) == 1:
                assert payload["source_expansion_available"]
                assert payload["sources"][1]["content_mode"] == "preview"
                return {"content": json.dumps({"status": "needs_sources", "reason": "Need all readings", "source_refs": [root]})}
            assert not payload["source_expansion_available"]
            assert payload["sources"][1]["content_mode"] == "full"
            assert payload["sources"][1]["content"] == raw
            assert payload["sources"][2]["content"] == metadata
            return {"content": '{"status":"supported","reason":"checked all readings"}'}

    owner = SimpleNamespace(_evidence_validation_enabled=True, model_client=Validator())
    answer = await invoke_evidence(owner, state, "add_evidence", args)
    assert len(requests) == 2 and answer["validation_status"] == "supported"
    assert not state.compacted  # validation previews have a separate, smaller size budget
    assert [run["processing_result"]["status"] for run in owner._evidence_validation_runs] == [
        "needs_sources", "supported"]
    assert [run["attempt"] for run in owner._evidence_validation_runs] == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("request_kind", ["unknown", "metadata", "direct", "unrelated", "second_round", "budget"])
async def test_expansion_is_scoped_bounded_and_fail_closed(request_kind, monkeypatch):
    state = ProductEvidenceSession()
    root, meta, direct, _, _, args = data_sources(state)
    unrelated = state.register_result("other", tool_name="unrelated", content="secret not in chain")
    selected = {"unknown": "S999", "metadata": meta, "direct": direct, "unrelated": unrelated,
                "second_round": root, "budget": root}[request_kind]
    calls = []

    class Validator:
        async def chat(self, *, messages, tools):
            assert not tools
            calls.append(json.loads(messages[1]["content"]))
            return {"content": json.dumps({"status": "needs_sources", "reason": "More facts",
                                            "source_refs": [selected]})}

    if request_kind == "budget":
        # The preview fits, but the full expanded payload does not.
        preview = state._validated_record(args)
        initial = build_validation_payload(state, preview)[0]
        monkeypatch.setattr("cli_agent.evidence.validation.MAX_VALIDATION_BYTES", len(initial.encode()) + 8)
    owner = SimpleNamespace(_evidence_validation_enabled=True, model_client=Validator())
    answer = await invoke_evidence(owner, state, "add_evidence", args)
    assert answer["status"] in {"rejected", "error"}
    assert not state.compacted and not state.evidences
    assert len(calls) == (2 if request_kind == "second_round" else 1)
    assert "secret not in chain" not in json.dumps(calls)


def test_validation_output_requires_refs_exclusively_for_expansion():
    with pytest.raises(ValueError):
        EvidenceValidationOutput(status="needs_sources", reason="missing")
    with pytest.raises(ValueError):
        EvidenceValidationOutput(status="needs_sources", reason="missing", source_refs=["S1", "S1"])
    with pytest.raises(ValueError):
        EvidenceValidationOutput(status="supported", reason="checked", source_refs=["S1"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reason_length", [1001, 2000, 2001])
async def test_product_validation_reason_length_limit(reason_length):
    state = ProductEvidenceSession()
    _, _, _, _, _, args = data_sources(state)
    reason = "a" * reason_length
    response = "```json\n" + json.dumps({"status": "supported", "reason": reason}) + "\n```"
    calls = []

    class Validator:
        async def chat(self, *, messages, tools):
            assert not tools
            calls.append(messages)
            return {"content": response}

    owner = SimpleNamespace(_evidence_validation_enabled=True, model_client=Validator())
    answer = await invoke_evidence(owner, state, "add_evidence", args)
    if reason_length <= 2000:
        assert answer["validation_status"] == "supported"
        assert len(calls) == 1
        assert owner._evidence_validation_runs[0]["processing_result"]["reason"] == reason
        assert state.evidences["finding"]["validation_status"] == "supported"
    else:
        assert answer["status"] == "error"
        assert len(calls) == 2
        assert all(run["processing_result"]["error_type"] == "ValidationError"
                   for run in owner._evidence_validation_runs)
        assert not state.evidences and not state.compacted


def test_recall_is_paged_and_only_for_compacted_retained_tool_sources(monkeypatch):
    state = EvidenceSession()
    content = "😀" * (MAX_SOURCE_RECALL_CHARS + 3)
    ref = state.register_result("raw", tool_name="read", content=content)
    unrelated = state.register_result("other", tool_name="other", content="not compacted")
    absent = state.register_result("absent", tool_name="missing")
    context = state.register_context("sdk", "knowledge", "context")
    state.add_evidence({"id": "finding", "type": "observation", "statement": "finding",
                        "source_refs": [ref, absent, context]})
    assert state.compacted == {"raw"}
    first = state.recall_source(ref, recall_call_id="recall-1")
    second = state.recall_source(ref, first["next_offset"])
    assert first["content"] + second["content"] == content and second["next_offset"] is None
    assert state.model_snapshot()["compacted_sources"][ref]["total_chars"] == len(content)
    for blocked in (unrelated, absent, context, "S999"):
        with pytest.raises(EvidenceInputError, match="unavailable"):
            state.recall_source(blocked)
    with pytest.raises(EvidenceInputError, match="offset"):
        state.recall_source(ref, -1)
    # A subsequent accepted finding citing the original source also compacts
    # the recall traffic, without allocating a new source.
    state.add_evidence({"id": "next", "type": "observation", "statement": "new finding", "source_refs": [ref]})
    assert state.compacted == {"raw", "recall-1"}
    state.set_source_recall_enabled(False)
    assert "raw" not in state.compacted
    with pytest.raises(EvidenceInputError, match="unavailable"):
        state.recall_source(ref)
    state.set_source_recall_enabled(True)
    monkeypatch.setattr("cli_agent.evidence.core.MAX_SOURCE_CATALOG_BYTES", 1)
    state.add_evidence({"id": "other", "type": "observation", "statement": "other", "source_refs": [unrelated]})
    assert "other" not in state.compacted


@pytest.mark.asyncio
async def test_native_agent_can_recall_result_and_recompact_recall_without_new_source():
    state = EvidenceSession()
    step = 0

    def read():
        return "ORIGINAL DETAILS and further measurements " * 130

    def request(messages, info):
        nonlocal step
        step += 1
        returns = [part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
        if step == 1:
            return ModelResponse(parts=[ToolCallPart("read", {}, "read")])
        if step in {2, 4}:
            if step == 4:
                recall = next(p for p in returns if p.tool_name == "agent__get_source")
                assert recall.content["content"] == read()
                assert recall.content["source_ref"] == "S1"
            return ModelResponse(parts=[ToolCallPart("agent__add_evidence", {
                "id": f"finding-{step}", "type": "observation", "statement": "finding", "source_refs": ["S1"]}, f"add-{step}")])
        if step == 3:
            assert next(p.content for p in returns if p.tool_name == "read") == {
                "source_ref": "S1", "status": "success", "compacted": True,
                "evidence_refs": ["E1"], "retrievable": True,
            }
            assert "S1" in state.model_snapshot()["compacted_sources"]
            return ModelResponse(parts=[ToolCallPart("agent__get_source", {"source_ref": "S1"}, "recall")])
        assert step == 5
        expected = {"source_ref": "S1", "status": "success", "compacted": True,
                    "evidence_refs": ["E1", "E2"], "retrievable": True}
        assert next(p.content for p in returns if p.tool_name == "agent__get_source") == expected
        assert next(p.content for p in returns if p.tool_name == "read") == expected
        return ModelResponse(parts=[TextPart("done")])

    agent = Agent(FunctionModel(request), tools=[read], capabilities=[EvidenceCapability(session=state)])
    result = await agent.run("Read and inspect the source")
    assert result.output == "done"
    assert [s["source_ref"] for s in state.tool_results.values() if s["source_ref"].startswith("S")] == ["S1"]


@pytest.mark.asyncio
async def test_standalone_prompted_output_expansion_is_tool_free():
    session = EvidenceSession()
    root, _, result_ref, raw, _, args = data_sources(session)
    model_steps = 0
    validation_steps = 0

    def main(messages, info):
        nonlocal model_steps
        model_steps += 1
        if model_steps == 1:
            return ModelResponse(parts=[ToolCallPart("agent__add_evidence", args, "add")])
        return ModelResponse(parts=[TextPart("done")])

    def validate(messages, info):
        nonlocal validation_steps
        validation_steps += 1
        assert not info.function_tools and not info.output_tools
        payload = json.loads(messages[-1].parts[-1].content)
        assert payload["sources"][0]["source_ref"] == result_ref
        if validation_steps == 1:
            assert payload["source_expansion_available"]
            return ModelResponse(parts=[TextPart(json.dumps({"status": "needs_sources", "reason": "need rows",
                                                             "source_refs": [root]}))])
        assert not payload["source_expansion_available"]
        assert payload["sources"][1]["content"] == raw
        return ModelResponse(parts=[TextPart('{"status":"supported","reason":"checked"}')])

    agent = Agent(FunctionModel(main), capabilities=[EvidenceCapability(
        session=session, validation_enabled=True, validation_model=FunctionModel(validate))])
    assert (await agent.run("Check the registered result")).output == "done"
    assert validation_steps == 2
    assert session.evidences["finding"]["validation_status"] == "supported"


@pytest.mark.asyncio
async def test_technical_retry_budget_is_shared_across_expansion_rounds():
    state = ProductEvidenceSession()
    root, _, _, _, _, args = data_sources(state)
    attempts = []

    class Validator:
        async def chat(self, *, messages, tools):
            attempts.append(json.loads(messages[1]["content"]))
            if len(attempts) == 2:
                return {"content": json.dumps({"status": "needs_sources", "reason": "need rows",
                                                "source_refs": [root]})}
            return {"content": "broken JSON"}

    owner = SimpleNamespace(_evidence_validation_enabled=True, model_client=Validator())
    answer = await invoke_evidence(owner, state, "add_evidence", args)
    assert answer["status"] == "error" and "retry exhausted" in answer["reason"]
    assert len(attempts) == 3 and not state.compacted and not state.evidences
    assert owner._evidence_validation_runs[0]["processing_result"]["will_retry"] is True
    assert owner._evidence_validation_runs[2]["processing_result"]["will_retry"] is False
