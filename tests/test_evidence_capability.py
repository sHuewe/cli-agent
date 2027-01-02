"""Standalone Pydantic AI evidence contracts against the pinned native graph."""
import asyncio
import json

import pytest
from pydantic_ai import Agent, DeferredToolRequests
from pydantic_ai.messages import (
    BinaryContent, ModelResponse, TextPart, ToolCallPart, ToolReturnPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.exceptions import ModelRetry

from cli_agent.capabilities import EvidenceCapability, EvidenceSession
from cli_agent.evidence.core import EvidenceInputError, EvidenceStore
from cli_agent.evidence.cleanup import apply_cleanup_delta


def scripted(*steps):
    steps = iter(steps)

    def request(messages, info):
        part = next(steps)
        if callable(part):
            part = part(messages, info)
        return ModelResponse(parts=[part])

    return FunctionModel(request)


def text(messages):
    return str([p.content for m in messages for p in m.parts if hasattr(p, "content")])


def verdict(status):
    return TextPart(json.dumps({"status": status, "reason": "checked source"}))


def add(refs, statement="The capacity is 5", id="finding", call_id="add"):
    return ToolCallPart("agent__add_evidence", {"id": id, "type": "observation",
                                               "statement": statement, "source_refs": refs}, call_id)


def test_source_snapshot_api_is_plan_independent_and_does_not_reregister():
    session = EvidenceSession()
    context_ref = session.add_context(kind="knowledge", label="spec", content="Capacity is 5")
    assert json.loads(session.get_source_snapshot(context_ref)["content"]) == "Capacity is 5"
    ref = session.register_result("call", tool_name="read", content="original")
    session.register_result("call", tool_name="read", content="replacement")
    assert session.get_source_snapshot(ref)["content"] == "original"
    missing = session.register_result("no-payload", tool_name="read")
    assert session.get_source_snapshot(missing)["content"] is None
    with pytest.raises(KeyError):
        session.get_source_snapshot("S999")


@pytest.mark.parametrize("bad_type", [None, "", "fact"])
def test_default_evidence_type_does_not_accept_explicit_invalid_values(bad_type):
    state = EvidenceSession()
    ref = state.register_result("call", tool_name="read", content="5")
    args = {"id": "finding", "statement": "Capacity might be 5", "source_refs": [ref]}
    with pytest.raises(EvidenceInputError, match="Invalid evidence type"):
        state.add_evidence({**args, "type": bad_type})
    assert not state.evidences
    state.add_evidence(args)
    assert state.evidences["finding"]["type"] == "hypothesis"


async def test_native_add_evidence_omitted_type_defaults_and_is_validated():
    state = EvidenceSession()
    ref = state.add_context(kind="knowledge", label="spec", content="Capacity may be 5")

    def save(messages, info):
        tool = next(tool for tool in info.function_tools if tool.name == "agent__add_evidence")
        schema = tool.parameters_json_schema
        assert "type" not in schema["required"]
        assert schema["properties"]["type"]["default"] == "hypothesis"
        return ToolCallPart("agent__add_evidence", {"id": "finding", "statement": "Capacity may be 5",
                                                   "source_refs": [ref]}, "add")

    def validate(messages, info):
        payload = json.loads(messages[-1].parts[-1].content)
        assert payload["evidence"]["type"] == "hypothesis"
        return verdict("supported")

    agent = Agent(scripted(save, TextPart("done")), capabilities=[
        EvidenceCapability(session=state, validation_enabled=True, validation_model=scripted(validate))
    ])
    await agent.run("Check capacity")
    assert state.evidences["finding"]["type"] == "hypothesis"
    assert state.evidences["finding"]["validation_status"] == "supported"


async def test_native_sources_validation_projection_and_plan_independence():
    session = EvidenceSession()
    assert session.add_context(kind="knowledge", label="spec", content="Capacity is 5") == "C1"

    def read():
        return {"capacity": 5}

    def start(messages, info):
        assert "C1" in text(messages) and "C2" in text(messages)
        assert "plan_step_id" not in str(info.function_tools)
        assert "agent__update_plan" not in str(info.function_tools)
        assert "agent__create_plan" not in str(info.function_tools)
        assert "agent__complete_plan_step" not in str(info.function_tools)
        return ToolCallPart("read", {}, "read-call")

    def save(messages, _):
        assert "S1" in text(messages) and any(p.tool_name == "read" and "capacity" in p.model_response_str()
                                              for m in messages for p in m.parts if isinstance(p, ToolReturnPart))
        return add(["S1", "C1", "C2"])

    def validate(messages, info):
        assert not info.function_tools and not info.output_tools
        payload = json.loads(messages[-1].parts[-1].content)
        assert [x["source_ref"] for x in payload["sources"]] == ["S1", "C1", "C2"]
        assert json.loads(payload["sources"][0]["content"]) == {"capacity": 5}
        assert payload["active_skill_knowledge"] == {"domain": "Rules"}
        return verdict("supported")

    def finish(messages, _):
        assert any(p.content == {"capacity": 5, "source_ref": "S1", "evidence_refs": ["E1"]}
                   for m in messages for p in m.parts if isinstance(p, ToolReturnPart))
        assert "E1" in text(messages)
        return TextPart("done")

    agent = Agent(scripted(start, save, finish), tools=[read], capabilities=[
        EvidenceCapability(session=session, validation_enabled=True,
                           validation_model=scripted(validate), skill_knowledge={"domain": "Rules"})
    ])
    result = await agent.run("Check capacity")
    assert result.output == "done"
    assert session.evidences["finding"]["validation_status"] == "supported"
    assert "plan" not in session.model_snapshot()
    assert "plan_step_id" not in session.evidences["finding"]
    assert any(p.content == {"capacity": 5} for m in result.all_messages()
               for p in m.parts if isinstance(p, ToolReturnPart))
    assert not any(isinstance(p.content, dict) and p.content.get("compacted") is True
                   for m in result.all_messages() for p in m.parts if isinstance(p, ToolReturnPart))
    assert session.model_snapshot()["evidence_source_refs"] == {"finding": "E1"}


async def test_rejection_technical_retry_and_successful_correction():
    state = EvidenceSession()

    def read():
        return "5"

    def rejected(messages, _):
        assert "contradicted" in text(messages)
        assert not any(isinstance(p.content, dict) and p.content.get("compacted") is True
                       for m in messages for p in m.parts if isinstance(p, ToolReturnPart))
        assert not state.evidences and not state.compacted
        return add(["S1"], "Capacity is 5", call_id="correction")

    def corrected(messages, _):
        assert "Superseded evidence rejection" in text(messages)
        assert any(p.tool_name == "read" and '"evidence_refs": ["E1"]' in p.model_response_str()
                   and "5" in p.model_response_str()
                   for m in messages for p in m.parts if isinstance(p, ToolReturnPart))
        return TextPart("ok")

    validator = scripted(verdict("contradicted"), TextPart("invalid JSON"), verdict("supported"))
    agent = Agent(scripted(ToolCallPart("read", {}, "read"), add(["S1"], "Capacity is 9"),
                           rejected, corrected), tools=[read], capabilities=[
        EvidenceCapability(session=state, validation_enabled=True, validation_model=validator)
    ])
    assert (await agent.run("Check")).output == "ok"
    assert state.evidences["finding"]["statement"] == "Capacity is 5"


async def test_missing_source_and_technical_failure_do_not_commit():
    session = EvidenceSession()
    agent = Agent(scripted(add(["S99"]), add(["C1"], call_id="second"), TextPart("done")),
                  capabilities=[EvidenceCapability(session=session, validation_enabled=True,
                                                  validation_model=scripted(TextPart("bad"), TextPart("bad")))])
    result = await agent.run("Capacity 5")
    assert not session.evidences and not session.compacted
    assert "Unbekannte source_ref" in text(result.all_messages())
    assert "validation unavailable" in text(result.all_messages())


async def test_user_source_context_stable_across_tasks_and_evidence_versions():
    session = EvidenceSession()
    session.add_context(kind="knowledge", label="spec", content="5")
    agent = Agent(scripted(add(["C1", "C2"]), TextPart("first")), capabilities=[EvidenceCapability(session=session)])
    first = await agent.run("Check 5")
    assert session.evidence_source_refs["finding"] == "E1"

    def update(messages, _):
        wire = text(messages)
        assert "C1" in wire and "C2" in wire and "C3" in wire and "E1" in wire
        return ToolCallPart("agent__update_evidence", {"id": "finding", "statement": "Different",
                                                       "source_refs": ["C3"]}, "revise")

    def finish(messages, _):
        assert "E2" in text(messages)
        return TextPart("second")

    next_agent = Agent(scripted(update, finish), capabilities=[EvidenceCapability(session=session)])
    await next_agent.run("New premise", message_history=first.all_messages())
    assert session.evidences["finding"]["statement"] == "Different"
    assert session.evidence_source_refs["finding"] == "E2"
    assert session._user_prompts
    session.remove_context("C1")
    assert "C1" not in session.active_context_refs


@pytest.mark.parametrize("approved", [True, False])
async def test_deferred_tools_and_denial(approved):
    state = EvidenceSession()

    def check(messages, _):
        if approved:
            assert "S1" in text(messages)
            return add(["S1"])
        assert "Quelle S" not in text(messages)
        return TextPart("denied")

    model = scripted(ToolCallPart("read", {}, "call"), check, *([TextPart("done")] if approved else []))
    agent = Agent(model, output_type=[str, DeferredToolRequests],
                  capabilities=[EvidenceCapability(session=state)])

    @agent.tool_plain(requires_approval=True)
    def read():
        return "5"

    first = await agent.run("Read")
    assert isinstance(first.output, DeferredToolRequests)
    assert not state.evidences
    await agent.run(message_history=first.all_messages(),
                    deferred_tool_results=first.output.build_results(approvals={"call": approved}))
    assert bool(state.evidences) is approved


async def test_native_retry_and_internal_tools_are_not_sources():
    session = EvidenceSession()

    def failed():
        raise ModelRetry("try again")

    agent = Agent(scripted(ToolCallPart("failed", {}, "retry"),
                           add(["C1"]), ToolCallPart("agent__remove_evidence", {"evidence_ids": ["finding"]}, "delete"),
                           TextPart("done")), tools=[failed], capabilities=[EvidenceCapability(session=session)])
    await agent.run("Premise")
    assert not session.evidences
    assert all(not x["source_ref"].startswith("S") for x in session.tool_results.values())


async def test_native_isolated_default_and_repeated_provider_ids():
    cap = EvidenceCapability()
    a = Agent(scripted(add(["C1"]), TextPart("done")), capabilities=[cap])
    b = Agent(scripted(add(["C1"]), TextPart("done")), capabilities=[cap])
    await a.run("First")
    await b.run("Second")
    assert cap.session is None

    state = EvidenceSession()
    def read():
        return "5"

    for i in range(2):
        a = Agent(scripted(ToolCallPart("read", {}, "same-id"), add([f"S{i+1}"], id=f"f{i}"),
                           TextPart("done")), tools=[read], capabilities=[EvidenceCapability(session=state)])
        await a.run(f"Question {i}")
    assert [r["source_ref"] for r in state.tool_results.values() if r["source_ref"].startswith("S")] == ["S1", "S2"]


def test_core_budget_plan_rejection_and_cleanup_atomic():
    core = EvidenceStore()
    ref = core.register_context("knowledge", "spec", "5")
    args = {"id": "a", "type": "observation", "statement": "5", "source_refs": [ref]}
    with pytest.raises(EvidenceInputError):
        core.add_evidence({**args, "plan_step_id": "step"})
    core.add_evidence(args)
    core.add_evidence({**args, "id": "b"})
    before = core.model_snapshot()
    with pytest.raises(ValueError):
        apply_cleanup_delta(core, {"remove": [], "update": [], "merge": [
            {"target_id": "a", "source_ids": ["b", "unknown"], "statement": "5"}]})
    assert core.model_snapshot() == before
    assert apply_cleanup_delta(core, {"remove": [], "update": [], "merge": [
        {"target_id": "a", "source_ids": ["b"], "statement": "5"}]})
    assert list(core.evidences) == ["a"]


async def test_native_image_validation_has_original():
    session = EvidenceSession()
    image = BinaryContent(b"test-image", media_type="image/png")

    def verify(messages, _):
        prompt = messages[-1].parts[-1].content
        assert any(isinstance(item, BinaryContent) and item.data == image.data for item in prompt)
        assert "attached_image_positions" in str(prompt)
        return verdict("supported")

    agent = Agent(scripted(add(["C1"]), TextPart("done")), capabilities=[
        EvidenceCapability(session=session, validation_enabled=True, validation_model=scripted(verify))
    ])
    await agent.run(["Check this image", image])
    assert session.evidences["finding"]["validation_status"] == "supported"


async def test_concurrent_session_rejected():
    state = EvidenceSession()
    entered, release = asyncio.Event(), asyncio.Event()

    async def request(messages, info):
        entered.set()
        await release.wait()
        return ModelResponse(parts=[TextPart("done")])

    cap = EvidenceCapability(session=state)
    first = Agent(FunctionModel(request), capabilities=[cap])
    second = Agent(scripted(TextPart("not reached")), capabilities=[cap])
    task = asyncio.create_task(first.run("First"))
    await entered.wait()
    try:
        with pytest.raises(RuntimeError, match="concurrent"):
            await second.run("Second")
    finally:
        release.set()
        await task


@pytest.mark.parametrize("cleanup_verdict", ["supported", "contradicted"])
async def test_native_cleanup_validates_rewrites_before_atomic_commit(cleanup_verdict):
    state = EvidenceSession()
    long_text = "A" * 1100
    calls = 0

    def read():
        return "source"

    def main(messages, _):
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelResponse(parts=[ToolCallPart("read", {}, f"call-{i}") for i in range(10)])
        if calls == 2:
            return ModelResponse(parts=[add(["S1"], long_text, id=f"f{i}", call_id=f"add-{i}")
                                        for i in range(3)])
        return ModelResponse(parts=[TextPart("done")])

    def cleanup(messages, info):
        assert not info.function_tools and not info.output_tools
        return TextPart(json.dumps({"remove": [], "update": [{"id": "f0", "statement": "Short"}], "merge": []}))

    agent = Agent(FunctionModel(main), tools=[read], capabilities=[
        EvidenceCapability(session=state, validation_enabled=True,
                           validation_model=scripted(*[verdict("supported") for _ in range(3)],
                                                     verdict(cleanup_verdict)),
                           cleanup_model=scripted(cleanup))
    ])
    await agent.run("Check")
    assert state.evidences["f0"]["statement"] == ("Short" if cleanup_verdict == "supported" else long_text)
    assert len(state.evidences) == 3


async def test_registered_original_image_context():
    state = EvidenceSession()
    binary = BinaryContent(b"test-image", media_type="image/png")
    assert state.add_context(kind="image_extraction", label="photo", content="Observations",
                             images=(binary,)) == "C1"

    def validate(messages, _):
        assert any(isinstance(i, BinaryContent) and i.data == binary.data
                   for i in messages[-1].parts[-1].content)
        return verdict("supported")

    agent = Agent(scripted(add(["C1"]), TextPart("done")), capabilities=[
        EvidenceCapability(session=state, validation_enabled=True, validation_model=scripted(validate))
    ])
    await agent.run("Check")
    assert state.evidences["finding"]["validation_status"] == "supported"
    with pytest.raises(ValueError, match="original"):
        state.add_context(kind="image_extraction", label="photo", content="Observations")


async def test_validation_budget_and_invalid_updates():
    state = EvidenceSession()
    agent = Agent(scripted(add(["C1"]), ToolCallPart("agent__update_evidence",
                                                    {"id": "missing", "statement": "New"}, "upd"),
                           TextPart("done")),
                  capabilities=[EvidenceCapability(session=state, validation_enabled=True,
                                                   max_validation_calls=0)])
    result = await agent.run("Premise")
    assert "budget exhausted" in text(result.all_messages())
    assert "Evidence-ID nicht gefunden" in text(result.all_messages())
    assert not state.evidences


async def test_tool_generated_user_content_does_not_create_user_source():
    from pydantic_ai.messages import ToolReturn

    state = EvidenceSession()

    def read():
        return ToolReturn(return_value="5", content="Generated tool context, not a user premise.")

    agent = Agent(scripted(ToolCallPart("read", {}, "read"), TextPart("done")), tools=[read],
                  capabilities=[EvidenceCapability(session=state)])
    result = await agent.run("Original premise")
    assert "Generated tool context" in text(result.all_messages())
    assert [entry["source_ref"] for entry in state.tool_results.values()
            if entry["tool_name"] == "user_message"] == ["C1"]
    assert [entry["source_ref"] for entry in state.tool_results.values()
            if entry["tool_name"] == "read"] == ["S1"]


async def test_default_validator_model_and_rejected_revision():
    session = EvidenceSession()
    main_model = scripted(add(["C1"]), verdict("supported"),
                          ToolCallPart("agent__update_evidence",
                                       {"id": "finding", "statement": "False"}, "revise"),
                          verdict("insufficient_sources"), TextPart("done"))
    agent = Agent(main_model, capabilities=[EvidenceCapability(session=session, validation_enabled=True)])
    await agent.run("Capacity 5")
    assert session.evidences["finding"]["statement"] == "The capacity is 5"
    assert session.evidences["finding"]["validation_status"] == "supported"


async def test_user_evidence_is_an_immutable_user_premise_not_validated_by_model():
    session = EvidenceSession()
    source = session.register_result("original", tool_name="sensor", content="capacity 5")
    session.add_evidence({"id": "finding", "type": "observation",
                          "statement": "Capacity 5", "source_refs": [source]})
    session.evidences["finding"]["validation_status"] = "supported"
    session.sync_evidence_sources()
    old_ref = session.evidence_source_refs["finding"]
    before = dict(session.context_source_aliases.refs)
    with pytest.raises(EvidenceInputError):
        session.set_user_evidence({"id": "finding", "type": "observation",
                                   "statement": "Changed capacity", "source_refs": ["S99"]}, create=False)
    assert session.context_source_aliases.refs == before
    assert session.evidences["finding"]["validation_status"] == "supported"
    session.set_user_evidence({"id": "finding", "type": "observation",
                               "statement": "User assumes capacity 9", "source_refs": []}, create=False)
    manual = session.evidences["finding"]
    assert manual["validation_status"] == "user_provided"
    assert manual["tool_calls"][0]["tool_name"] == "user_evidence"
    assert "User assumes capacity 9" in session.source_payloads[manual["tool_calls"][0]["call_id"]]
    assert old_ref not in session.active_context_refs
    session.set_user_evidence({"id": "new", "type": "hypothesis", "statement": "Another premise",
                               "source_refs": [source]}, create=True)
    assert session.evidences["new"]["tool_calls"][0]["source_ref"] == source

    def start(messages, _):
        assert "User assumes capacity 9" in text(messages)
        assert "user_provided" in text(messages)
        return ToolCallPart("agent__update_evidence", {"id": "finding", "statement": "Overwrite"}, "overwrite")

    def remove(messages, _):
        assert "user-provided evidence is read-only" in text(messages)
        return ToolCallPart("agent__remove_evidence", {"evidence_ids": ["new"]}, "delete")

    def finish(messages, _):
        assert "user-provided evidence is read-only" in text(messages)
        return TextPart("done")

    def forbidden(*_args):
        pytest.fail("No model validation of manual entries or blocked changes.")

    agent = Agent(scripted(start, remove, finish), capabilities=[
        EvidenceCapability(session=session, validation_enabled=True, validation_model=FunctionModel(forbidden))
    ])
    await agent.run("Read human findings")
    assert session.evidences["finding"] == manual
    assert "new" in session.evidences
    assert session.evidence_source_refs["finding"] != old_ref


def test_manual_evidence_failed_registration_is_atomic():
    session = EvidenceSession()
    # Full finding budget; a new user source must not survive the failed add.
    for i in range(64):
        session.set_user_evidence({"id": f"user-{i}", "type": "observation", "statement": "premise",
                                   "source_refs": []}, create=True)
    before = (dict(session.tool_results), dict(session.source_payloads),
              dict(session.context_source_aliases.refs), set(session.active_context_refs))
    with pytest.raises(EvidenceInputError, match="Evidence limit"):
        session.set_user_evidence({"id": "overflow", "type": "observation", "statement": "another",
                                   "source_refs": []}, create=True)
    assert before == (session.tool_results, session.source_payloads,
                      session.context_source_aliases.refs, session.active_context_refs)


async def test_cleanup_rejects_delta_touching_user_evidence_before_validation():
    from types import SimpleNamespace
    state = EvidenceSession()
    for i in range(3):
        state.set_user_evidence({"id": f"human-{i}", "type": "observation", "statement": "x" * 1100,
                                 "source_refs": []}, create=True)
    observed = []

    async def runner(**kwargs):
        assert kwargs["phase"] == "cleanup"
        return {"remove": [], "update": [{"id": "human-0", "statement": "Overwrite"}], "merge": []}

    cap = EvidenceCapability(session=state, validation_enabled=True, model_runner=runner,
                             cleanup_observer=observed.append)
    cap._completed_results = 10
    await cap._maybe_cleanup(SimpleNamespace(model=None), [])
    assert observed == ["rejected"]
    assert state.evidences["human-0"]["statement"] == "x" * 1100
    assert state.evidences["human-0"]["validation_status"] == "user_provided"
    assert cap._validation_calls == 0


async def test_successful_evidence_mutations_return_exact_current_version_reference():
    state = EvidenceSession()
    ref = state.add_context(kind="knowledge", label="spec", content="Capacity is 5")

    def returned(messages, call_id):
        return next(p.content for m in messages for p in m.parts
                    if isinstance(p, ToolReturnPart) and p.tool_call_id == call_id)

    seen = {}

    def revise(messages, _):
        result = returned(messages, "add")
        assert result["evidence_id"] == "finding"
        assert result["evidence_ref"] == state.evidence_source_refs["finding"]
        seen["first"] = result["evidence_ref"]
        return ToolCallPart("agent__update_evidence", {"id": "finding", "statement": "Capacity is 5 units"}, "update")

    def remove(messages, _):
        result = returned(messages, "update")
        assert result["evidence_id"] == "finding"
        assert result["evidence_ref"] == state.evidence_source_refs["finding"]
        assert result["evidence_ref"] != seen["first"]
        return ToolCallPart("agent__update_evidence", {"id": "finding", "remove": True}, "remove")

    def finish(messages, _):
        result = returned(messages, "remove")
        assert result["status"] == "success"
        assert result["evidence_ref"] is None
        assert "finding" not in state.evidence_source_refs
        return TextPart("done")

    agent = Agent(scripted(add([ref]), revise, remove, finish),
                  capabilities=[EvidenceCapability(session=state)])
    await agent.run("Check the capacity")


def test_evidence_tool_descriptions_prefer_direct_analysis_results():
    tools = {tool.name: tool.description for tool in EvidenceCapability.tool_definitions()}
    for name in ("agent__add_evidence", "agent__update_evidence"):
        description = " ".join(tools[name].split())
        assert "Prefer analysis outputs over their inputs" in description
        assert "cite upstream sources only when needed beyond recorded lineage" in description
    instructions = " ".join(EvidenceCapability().get_instructions().split())
    assert "Prefer analysis outputs over their inputs" in instructions
    assert "cite upstream sources only when needed beyond recorded lineage" in instructions
