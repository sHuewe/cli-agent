"""Plan completion contracts and optional host-owned evidence protection."""
import copy
import json
from types import SimpleNamespace

import pytest

from cli_agent.capabilities import EvidenceCapability, EvidenceSession
from cli_agent.evidence.core import EvidenceInputError
from cli_agent.native.evidence import EvidenceProductBridge
from cli_agent.runtime.product_phase import _complete_plan_step, _create_plan, _update_plan, run_product_phase
from cli_agent.state.plan import COMPLETE_PLAN_STEP_TOOL, CREATE_PLAN_TOOL, MAX_PLAN_STEPS, PLAN_TOOL, PlanState
from cli_agent.state.product_evidence import ProductEvidenceSession


def finding(state, key="fact", *, status=None):
    ref = state.register_context("knowledge", "reading", "Temperature 21 C")
    state.add_evidence({"id": key, "type": "observation",
                        "statement": "Temperature 21 C", "source_refs": [ref]})
    if status:
        state.evidences[key]["validation_status"] = status
    state.sync_evidence_sources()
    return state.evidence_source_refs[key]


def plan():
    return {"goal": "Check temperature", "steps": [
        {"id": "read", "description": "Read temperature", "status": "in_progress"},
        {"id": "answer", "description": "Answer", "status": "pending"},
    ]}


def complete(refs, step="read"):
    return {"steps": [{"id": step, "status": "completed", "evidence_refs": refs}]}


def test_planning_without_evidence_dependency_is_unchanged():
    state = PlanState()
    state.update(plan())
    state.update({"steps": [{"id": "read", "status": "completed"}]})
    assert state.plan["steps"][0]["status"] == "completed"


def test_initial_plan_accepts_empty_remove_list_without_changing_contract():
    expected = plan()
    state = PlanState()
    assert state.update({**expected, "remove_step_ids": []})["status"] == "created"
    assert state.plan == expected


@pytest.mark.parametrize("remove", [["read"], None, "", {}, False])
def test_initial_plan_rejects_nonempty_or_malformed_remove_list(remove):
    state = PlanState()
    with pytest.raises(ValueError, match="Initial plan cannot remove steps"):
        state.update({**plan(), "remove_step_ids": remove})
    assert state.plan is None


def test_initial_plan_with_empty_remove_list_still_requires_accepted_evidence():
    state = ProductEvidenceSession()
    invalid = plan()
    invalid["steps"][0]["status"] = "completed"
    with pytest.raises(ValueError, match="requires evidence_refs"):
        state.update_plan({**invalid, "remove_step_ids": []}, validation_required=True)
    assert state.plan is None
    assert not state.protected_evidence_ids


@pytest.mark.asyncio
async def test_initial_plan_missing_fields_feedback_and_retry():
    state = ProductEvidenceSession()
    owner = SimpleNamespace(_evidence_state=state, _evidence_validation_enabled=True)

    async def call(args):
        status, content = await _create_plan(owner, json.dumps(args), [], "plan-call")
        return status, json.loads(content)

    proposed = {"goal": "Analyze phase L2", "steps": [
        {"id": "fetch_history", "status": "pending"},
        {"id": "calculate_energy", "status": "pending"},
        {"id": "find_max_power", "status": "pending"},
        {"id": "identify_load_intervals", "status": "pending"},
    ]}
    status, result = await call(proposed)
    assert status == result["status"] == "error"
    assert "No plan exists yet" in result["error"]
    assert "Every step requires id, description and status" in result["error"]
    assert result["step_errors"] == [
        {"step_index": i, "step_id": step["id"], "missing_fields": ["description"]}
        for i, step in enumerate(proposed["steps"])
    ]
    assert result["plan"] is state.plan is None

    # Reproduce the partial correction: the first step is still missing its description.
    for step in proposed["steps"][1:]:
        step["description"] = "Analyze " + step["id"]
    status, result = await call(proposed)
    assert status == "error"
    assert result["step_errors"] == [
        {"step_index": 0, "step_id": "fetch_history", "missing_fields": ["description"]},
    ]
    assert result["plan"] is state.plan is None

    proposed["steps"][0]["description"] = "Fetch the history"
    status, result = await call(proposed)
    assert status == "success"
    assert result["status"] == "created"
    assert state.plan == proposed
    assert not state.protected_evidence_ids


@pytest.mark.asyncio
async def test_plan_patch_missing_fields_feedback_does_not_change_existing_plan():
    state = ProductEvidenceSession()
    state.update_plan(plan())
    owner = SimpleNamespace(_evidence_state=state)
    before = copy.deepcopy(state.plan)
    status, raw = await _update_plan(owner, {"steps": [
        {"id": "read", "status": "pending"},  # Valid patch, omitted description is fine.
        {"id": "new-1", "status": "pending"},
        {"id": "new-2"},
        {"description": "Unidentified step", "status": "pending"},
    ]}, [], "patch")
    result = json.loads(raw)
    assert status == result["status"] == "error"
    assert "Only existing steps can be patched" in result["error"]
    assert result["step_errors"] == [
        {"step_index": 1, "step_id": "new-1", "missing_fields": ["description"]},
        {"step_index": 2, "step_id": "new-2", "missing_fields": ["description", "status"]},
        {"step_index": 3, "missing_fields": ["id"]},
    ]
    assert state.plan == before
    assert result["plan"] == state.compact_plan(before)
    status, raw = await _update_plan(owner, {"steps": [
        {"id": "read", "status": "pending"},
        {"id": "new-1", "description": "New", "status": "pending"},
    ]}, [], "patch-corrected")
    assert status == "success"
    assert json.loads(raw)["status"] == "updated"
    assert state.plan["steps"][0]["description"] == before["steps"][0]["description"]


@pytest.mark.asyncio
async def test_plan_feedback_missing_top_level_fields_and_bounded_safe_step_errors():
    state = ProductEvidenceSession()
    owner = SimpleNamespace(_evidence_state=state)
    status, raw = await _create_plan(owner, {}, [], "empty")
    assert status == "error"
    assert json.loads(raw)["missing_fields"] == ["goal", "steps"]
    state.update_plan(plan())
    unsafe_id = "do not echo this invalid identifier\n" * 100
    status, raw = await _update_plan(owner, {"steps": [
        {"id": unsafe_id}, *[{"id": f"new-{i}"} for i in range(MAX_PLAN_STEPS)],
    ]}, [], "many")
    result = json.loads(raw)
    assert status == "error"
    assert result["more_step_errors"] is True
    assert len(result["step_errors"]) == MAX_PLAN_STEPS
    assert "step_id" not in result["step_errors"][0]
    assert unsafe_id[:30] not in raw
    assert state.plan == plan()


def test_plan_tool_description_explains_initial_creation_and_patch_semantics():
    create = CREATE_PLAN_TOOL["function"]
    update = PLAN_TOOL["function"]
    assert "agent__update_plan" in create["description"]
    assert "agent__create_plan" in update["description"]
    assert "Partial updates are only allowed for existing steps" in update["description"]
    for function in (create, update):
        assert "agent__complete_plan_step" in function["description"]
        step_fields = function["parameters"]["properties"]["steps"]["items"]["properties"]
        assert "completed" not in step_fields["status"]["enum"]
        assert "evidence_refs" not in step_fields
    completion = COMPLETE_PLAN_STEP_TOOL["function"]
    assert "evidence-backed completion is recommended" in completion["description"]
    assert "step_id" in completion["parameters"]["required"]
    assert completion["parameters"]["properties"]["evidence_ids"]["default"] == []
    assert completion["parameters"]["properties"]["source_refs"]["default"] == []
    assert set(completion["parameters"]["properties"]) == {"step_id", "evidence_ids", "source_refs"}
    assert create["parameters"]["required"] == ["goal", "steps"]
    assert create["parameters"]["properties"]["steps"]["items"]["required"] == ["id", "description", "status"]
    assert "remove_step_ids" not in create["parameters"]["properties"]
    assert update["parameters"]["required"] == []
    assert update["parameters"]["properties"]["steps"]["items"]["required"] == ["id"]
    assert "remove_step_ids" in update["parameters"]["properties"]


@pytest.mark.asyncio
async def test_create_and_update_tools_enforce_distinct_lifecycle():
    state = ProductEvidenceSession()
    owner = SimpleNamespace(_evidence_state=state)
    status, raw = await _update_plan(owner, plan(), [], "update-without-plan")
    assert status == "error"
    assert "agent__create_plan" in json.loads(raw)["error"]
    assert state.plan is None

    status, raw = await _create_plan(owner, {**plan(), "remove_step_ids": []}, [], "bad-create")
    assert status == "error"
    assert state.plan is None
    status, raw = await _create_plan(owner, plan(), [], "create")
    assert status == "success"
    assert json.loads(raw)["status"] == "created"
    before = copy.deepcopy(state.plan)

    replacement = {"goal": "Replace", "steps": [
        {"id": "replacement", "description": "Replacement", "status": "pending"},
    ]}
    status, raw = await _create_plan(owner, replacement, [], "duplicate-create")
    assert status == "error"
    assert "agent__update_plan" in json.loads(raw)["error"]
    assert state.plan == before

    status, raw = await _update_plan(owner, {"steps": [
        {"id": "read", "status": "pending"},
    ]}, [], "update")
    assert status == "success"
    assert json.loads(raw)["status"] == "updated"
    assert state.plan["steps"][0] == {**before["steps"][0], "status": "pending"}
    state.begin_task()
    assert state.plan is None
    assert (await _create_plan(owner, replacement, [], "next-task"))[0] == "success"


@pytest.mark.asyncio
async def test_only_complete_tool_can_set_completed_or_evidence_refs():
    state = ProductEvidenceSession()
    ref = finding(state, status="supported")
    owner = SimpleNamespace(_evidence_state=state, _evidence_validation_enabled=True)
    proposal = plan()
    proposal["steps"][0].update(status="completed", evidence_refs=[ref])
    status, raw = await _create_plan(owner, proposal, [], "invalid-create")
    assert status == "error"
    assert "agent__complete_plan_step" in json.loads(raw)["error"]
    assert state.plan is None
    assert not state.protected_evidence_ids

    assert (await _create_plan(owner, plan(), [], "create"))[0] == "success"
    before = copy.deepcopy(state.plan)
    for patch in (
        {"id": "read", "status": "completed"},
        {"id": "read", "evidence_refs": [ref]},
        {"id": "read", "evidence_ids": ["fact"]},
        {"id": "read", "source_refs": ["S1"]},
        {"id": "new", "description": "New", "status": "completed"},
    ):
        status, raw = await _update_plan(owner, {"steps": [patch]}, [], "invalid-update")
        assert status == "error"
        assert "agent__complete_plan_step" in json.loads(raw)["error"]
        assert state.plan == before
        assert not state.protected_evidence_ids

    # Recover the specific error pattern from smaller models placing refs
    # at the top level of the update request.
    status, raw = await _update_plan(owner, {"steps": [{"id": "read", "status": "completed"}],
                                             "evidence_refs": [ref]}, [], "wrong-level")
    assert status == "error"
    assert "agent__complete_plan_step" in json.loads(raw)["error"]
    assert state.plan == before


@pytest.mark.asyncio
async def test_completion_without_evidence_then_refinement_and_replacement():
    state = ProductEvidenceSession()
    owner = SimpleNamespace(_evidence_state=state, _evidence_validation_enabled=True)

    async def call(args):
        status, raw = await _complete_plan_step(owner, args, [], "complete")
        return status, json.loads(raw)

    assert (await call({"step_id": "read", "evidence_ids": []}))[0] == "error"
    assert state.plan is None
    state.update_plan(plan())
    # Both an explicit empty list and an omitted list are accepted.
    for args in ({"step_id": "read", "evidence_ids": []}, {"step_id": "answer"}):
        status, response = await call(args)
        assert status == "success"
        assert response["status"] == "updated"
        assert "recommended" in response["message"]
        step = next(s for s in state.plan["steps"] if s["id"] == args["step_id"])
        assert step["status"] == "completed"
        assert step["evidence_refs"] == []
        assert not state.protected_evidence_ids
    status, response = await call({"step_id": "read", "evidence_ids": []})
    assert status == "success"
    assert response["status"] == "unchanged"
    assert "recommended" in response["message"]

    first = finding(state, "first", status="supported")
    second = finding(state, "second", status="supported")
    for ids, refs in ((["first"], [first]), (["first", "second"], [first, second]), (["second"], [second])):
        status, response = await call({"step_id": "read", "evidence_ids": ids})
        assert status == "success"
        assert response["status"] == "updated"
        assert state.plan["steps"][0]["evidence_refs"] == refs
        assert response["plan"]["steps"][0]["evidence_ids"] == ids
        assert response["plan"]["steps"][0]["source_refs"] == []
        assert "evidence_refs" not in response["plan"]["steps"][0]
        assert state.model_snapshot()["plan"]["steps"][0]["evidence_ids"] == ids
        assert state.snapshot()["plan"]["steps"][0]["evidence_refs"] == refs
        assert "message" not in response
    assert state.protected_evidence_ids == {"first", "second"}
    status, response = await call({"step_id": "read", "evidence_ids": ["second"]})
    assert status == "success" and response["status"] == "unchanged"
    assert state.protected_evidence_ids == {"first", "second"}

    # An already completed unbacked step can be edited without revalidation.
    status, raw = await _update_plan(owner, {"steps": [
        {"id": "answer", "description": "More precise answer"},
    ]}, [], "update")
    assert status == "success"
    assert state.plan["steps"][1]["evidence_refs"] == []

    # Removing a link does not release the previously protected findings.
    status, response = await call({"step_id": "read", "evidence_ids": []})
    assert status == "success"
    assert "recommended" in response["message"]
    assert state.protected_evidence_ids == {"first", "second"}
    state.begin_task()
    assert not state.protected_evidence_ids
    assert state.plan is None


@pytest.mark.asyncio
async def test_complete_plan_step_accepts_registered_sources_and_mixed_references():
    state = ProductEvidenceSession()
    owner = SimpleNamespace(_evidence_state=state, _evidence_validation_enabled=True)
    ref = state.register_result("read-call", tool_name="sensor__read", content="21 C")
    assert ref == "S1"
    failed = state.register_result("failed", tool_name="sandbox__execute_code",
                                   content="error", sandbox_exit_code=1)
    context = state.register_context("knowledge", "reading", "21 C")
    accepted = finding(state, "supported", status="supported")
    unchecked = finding(state, "unchecked")
    state.update_plan(plan())

    async def close(sources, ids=()):
        status, raw = await _complete_plan_step(owner, {"step_id": "read", "source_refs": sources,
                                                       "evidence_ids": list(ids)}, [], "complete")
        return status, json.loads(raw)

    status, response = await close([ref])
    assert status == "success"
    assert "not validated evidence" in response["message"]
    assert state.plan["steps"][0]["evidence_refs"] == [ref]
    assert not state.protected_evidence_ids

    # Every reference must pass its own checks before any change is applied.
    for sources, ids in (([ref, "S999"], []), ([ref], ["unchecked"]), ([context], []),
                         ([failed], []), ([ref, ref], []), ([ref], [accepted])):
        before = copy.deepcopy(state.plan)
        assert (await close(sources, ids))[0] == "error"
        assert state.plan == before
        assert not state.protected_evidence_ids

    state.update_plan({"steps": [{"id": "read", "description": "Retrieve reading"}]},
                      operation="update", validation_required=True)
    status, response = await close([ref], ["supported"])
    assert status == "success"
    assert "message" not in response
    assert state.plan["steps"][0]["evidence_refs"] == [ref, accepted]
    assert response["plan"]["steps"][0]["evidence_ids"] == ["supported"]
    assert response["plan"]["steps"][0]["source_refs"] == [ref]
    assert state.protected_evidence_ids == {"supported"}

    status, response = await close([ref])
    assert status == "success"
    assert state.plan["steps"][0]["evidence_refs"] == [ref]
    assert state.protected_evidence_ids == {"supported"}
    assert (await close([ref]))[1]["status"] == "unchanged"


@pytest.mark.parametrize("args", [
    {}, {"step_id": "missing"}, {"step_id": []}, {"step_id": "bad id"},
    {"step_id": "read", "status": "pending"},
    {"step_id": "read", "evidence_refs": ["E1"]},  # obsolete input
    {"step_id": "read", "evidence_ids": None},
    {"step_id": "read", "evidence_ids": ["E999"]},
    {"step_id": "read", "source_refs": ["S1"]},
    {"step_id": "read", "evidence_ids": ["first", "first"]},
    {"step_id": "read", "evidence_ids": [123]},
    {"step_id": "read", "evidence_ids": "first"},
    {"step_id": "read", "source_refs": ["E1"]},
    {"step_id": "read", "source_refs": "S1"},
    {"step_id": "read", "source_refs": None},
    {"step_id": "read", "evidence_ids": [f"fact{i}" for i in range(1, 18)]},
    {"step_id": "read", "evidence_ids": [f"fact{i}" for i in range(16)], "source_refs": ["S1"]},
])
def test_complete_plan_step_rejects_bad_inputs_atomically(args):
    state = ProductEvidenceSession()
    first = finding(state, "first", status="supported")
    state.update_plan(plan())
    state.complete_plan_step({"step_id": "read", "evidence_ids": ["first"]})
    before = copy.deepcopy(state.plan)
    protection = state.protected_evidence_ids
    with pytest.raises(ValueError):
        state.complete_plan_step(args)
    assert state.plan == before
    assert state.protected_evidence_ids == protection


def test_recompletion_checks_current_accepted_version_and_batch_barrier():
    state = ProductEvidenceSession()
    current = finding(state, "first", status="supported")
    rejected = finding(state, "rejected", status="contradicted")
    unchecked = finding(state, "unchecked")
    state.update_plan(plan())
    state.complete_plan_step({"step_id": "read"}, validation_required=True)
    before = copy.deepcopy(state.plan)
    for evidence_id in ("rejected", "unchecked"):
        with pytest.raises(ValueError, match="accepted evidence"):
            state.complete_plan_step({"step_id": "read", "evidence_ids": [evidence_id]}, validation_required=True)
    with pytest.raises(ValueError, match="separate model response"):
        state.complete_plan_step({"step_id": "read", "evidence_ids": ["first"]}, allow_completion=False)
    assert state.plan == before
    assert not state.protected_evidence_ids
    state.complete_plan_step({"step_id": "read", "evidence_ids": ["first"]}, validation_required=True)
    state.set_user_evidence({"id": "first", "type": "observation",
                             "statement": "Human corrected", "source_refs": []}, create=False)
    state.sync_evidence_sources()
    before = copy.deepcopy(state.plan)
    with pytest.raises(ValueError, match="Unknown evidence ID"):
        state.complete_plan_step({"step_id": "read", "evidence_ids": [current]}, validation_required=True)
    assert state.plan == before
    assert state.model_snapshot()["plan"]["steps"][0]["evidence_ids"] == ["first"]
    human = state.evidence_source_refs["first"]
    assert human != current
    result = state.complete_plan_step({"step_id": "read", "evidence_ids": ["first"]}, validation_required=True)
    assert result["status"] == "updated"
    assert result["changes"] == [{"id": "read", "action": "changed", "evidence_version_changed": True}]
    assert state.plan["steps"][0]["evidence_refs"] == [human]


@pytest.mark.parametrize("refs", [[], ["E999"], ["S1"], ["E1", "E1"], [123], "E1"])
def test_completion_rejects_missing_or_invalid_refs_atomically(refs):
    state = ProductEvidenceSession()
    ref = finding(state, status="supported")
    state.update_plan(plan())
    before = copy.deepcopy(state.plan)
    with pytest.raises(ValueError):
        state.update_plan({"steps": [complete([ref])["steps"][0],
                                     complete(refs, "answer")["steps"][0]]})
    assert state.plan == before
    assert not state.protected_evidence_ids


def test_completion_requires_accepted_current_version_and_human_override():
    state = ProductEvidenceSession()
    ref = finding(state)
    state.update_plan(plan())
    with pytest.raises(ValueError, match="accepted evidence"):
        state.update_plan(complete([ref]), validation_required=True)
    state.update_evidence({"id": "fact", "statement": "Updated 21 C"})
    with pytest.raises(ValueError, match="outdated"):
        state.update_plan(complete([ref]))
    state.set_user_evidence({"id": "fact", "type": "observation", "statement": "Human checked 21 C", "source_refs": []}, create=False)
    state.sync_evidence_sources()
    human_ref = state.evidence_source_refs["fact"]
    response = state.update_plan(complete([human_ref]), validation_required=True)
    assert response["plan"]["steps"][0]["evidence_refs"] == [human_ref]
    assert state.protected_evidence_ids == {"fact"}

    # A human override stays authoritative without unfreezing the finding
    # or reopening the step; later, unrelated plan updates remain possible.
    state.set_user_evidence({"id": "fact", "type": "observation", "statement": "Human corrected 22 C", "source_refs": []}, create=False)
    state.update_plan({"steps": [{"id": "answer", "status": "in_progress"}]})
    assert state.plan["steps"][0]["status"] == "completed"
    assert state.protected_evidence_ids == {"fact"}
    state.update_plan({"remove_step_ids": ["read"]})
    assert state.protected_evidence_ids == {"fact"}
    state.begin_task()
    assert state.plan is None
    assert not state.protected_evidence_ids
    assert state.evidences["fact"]["statement"] == "Human corrected 22 C"


@pytest.mark.asyncio
async def test_standalone_opt_in_protection_and_release():
    state = EvidenceSession()
    first = finding(state, "first")
    second = finding(state, "second")
    cap = EvidenceCapability(session=state, registered_sources=True)
    ctx = SimpleNamespace(run_id="run", tool_call_id="call", model=None)
    with pytest.raises(EvidenceInputError):
        state.protect_evidences([first, "E999"])
    assert not state.protected_evidence_ids
    state.protect_evidences([first, second])
    assert state.model_snapshot()["protected_evidence_ids"] == ["first", "second"]
    for name, args in [
        ("agent__update_evidence", {"id": "first", "statement": "Changed"}),
        ("agent__update_evidence", {"id": "first", "remove": True}),
        ("agent__remove_evidence", {"evidence_ids": ["first", "second"]}),
    ]:
        result = await cap.invoke_registered_tool(ctx, name, args)
        assert result["status"] == "error"
        assert "protected" in result["reason"]
    assert set(state.evidences) == {"first", "second"}
    # Protected findings can be cited normally.
    assert (await cap.invoke_registered_tool(ctx, "agent__add_evidence", {
        "id": "derived", "type": "observation", "statement": "21 C", "source_refs": [first],
    }))["status"] == "success"
    state.unprotect_evidences([first])
    assert (await cap.invoke_registered_tool(ctx, "agent__update_evidence", {
        "id": "first", "statement": "Changed",
    }))["status"] == "success"
    assert state.protected_evidence_ids == {"second"}
    state.unprotect_evidences()
    assert (await cap.invoke_registered_tool(ctx, "agent__remove_evidence", {
        "evidence_ids": ["second"],
    }))["status"] == "success"
    assert "protected_evidence_ids" not in state.model_snapshot()


def tool(call_id, name, args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": args}}


@pytest.mark.asyncio
async def test_main_model_receives_structured_plan_repair_feedback():
    state = ProductEvidenceSession()

    class Model:
        def __init__(self):
            self.requests = 0

        async def chat(self, *, messages, tools):
            self.requests += 1
            if self.requests == 1:
                return {"role": "assistant", "content": "", "tool_calls": [
                    tool("bad-plan", "agent__create_plan", {
                        "goal": "Check temperature",
                        "steps": [{"id": "read", "status": "in_progress"}],
                    }),
                ]}
            if self.requests == 2:
                result = json.loads(next(m["content"] for m in messages
                                         if m.get("tool_call_id") == "bad-plan"))
                assert result["status"] == "error"
                assert result["plan"] is None
                assert result["step_errors"] == [
                    {"step_index": 0, "step_id": "read", "missing_fields": ["description"]},
                ]
                return {"role": "assistant", "content": "", "tool_calls": [
                    tool("corrected-plan", "agent__create_plan", plan()),
                ]}
            assert state.plan == plan()
            return {"role": "assistant", "content": "done"}

    owner = SimpleNamespace(_evidence_state=state, model_client=Model(), _agui_frontend_tools={})
    assert await run_product_phase(owner, messages=[{"role": "system", "content": "rules"}],
                                   tools=state.tool_definitions(), routes={}, enabled_server_names=set(),
                                   max_tool_calls=4, phase="main") == "done"
    assert owner.model_client.requests == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_first", [False, True])
async def test_mixed_model_batch_cannot_complete_plan_and_preserves_rejection(plan_first):
    state = ProductEvidenceSession()
    valid = finding(state, status="supported")
    state.update_plan(plan())
    source_ref = state.evidences["fact"]["tool_calls"][0]["source_ref"]
    bad_args = {"id": "bad", "type": "observation", "statement": "Wrong claim",
                "source_refs": [source_ref]}
    good_args = {**bad_args, "id": "good", "statement": "Temperature 21 C"}
    rejected = tool("bad", "agent__add_evidence", bad_args)
    accepted = tool("good", "agent__add_evidence", good_args)
    closing = tool("close-early", "agent__complete_plan_step", {"step_id": "read", "evidence_ids": ["fact"]})
    batch = [closing, rejected, accepted] if plan_first else [rejected, accepted, closing]
    projections = []

    class Model:
        model = "test-validator"

        async def chat(self, *, messages, tools):
            if not tools:
                payload = json.loads(messages[-1]["content"])
                status = "contradicted" if "Wrong claim" in json.dumps(payload) else "supported"
                return {"content": json.dumps({"status": status, "reason": "checked source"})}
            projections.append(copy.deepcopy(messages))
            if len(projections) == 1:
                return {"role": "assistant", "content": "", "tool_calls": batch}
            if len(projections) == 2:
                assert state.plan["steps"][0]["status"] == "in_progress"
                assert not state.protected_evidence_ids
                assert "bad" not in state.evidences
                assert state.evidences["good"]["validation_status"] == "supported"
                feedback = {m["tool_call_id"]: json.loads(m["content"])
                            for m in messages if m.get("role") == "tool"}
                assert feedback["bad"]["status"] == "rejected"
                assert feedback["close-early"]["status"] == "error"
                assert "separate model response" in feedback["close-early"]["error"]
                calls = {c["id"]: c["function"]["arguments"]
                         for m in messages for c in m.get("tool_calls", [])}
                args = calls["bad"]
                assert (json.loads(args) if isinstance(args, str) else args) == bad_args
                assert "close-early" in calls and calls["close-early"] not in ({}, "{}")
                args = calls["good"]
                assert (json.loads(args) if isinstance(args, str) else args) == good_args
                return {"role": "assistant", "content": "", "tool_calls": [
                    tool("close", "agent__complete_plan_step", {"step_id": "read", "evidence_ids": [feedback["good"]["evidence_id"]]})]}
            assert state.plan["steps"][0]["status"] == "completed"
            assert state.protected_evidence_ids == {"good"}
            return {"role": "assistant", "content": "done"}

    from cli_agent.runtime.agent_conversation import ConversationMixin
    owner = SimpleNamespace(_evidence_state=state, _evidence_validation_enabled=True,
                            model_client=Model(), _agui_frontend_tools={})
    owner._append_tool_error = ConversationMixin._append_tool_error.__get__(owner)
    owner._discard_rejected_tool_call = ConversationMixin._discard_rejected_tool_call.__get__(owner)
    assert await run_product_phase(owner, messages=[{"role": "system", "content": "rules"}],
                                   tools=state.tool_definitions(), routes={}, enabled_server_names=set(),
                                   max_tool_calls=8, phase="main") == "done"


@pytest.mark.asyncio
async def test_override_bridge_tracks_unsplit_native_response():
    from pydantic_ai.messages import ModelResponse, ToolCallPart, TextPart
    phase = SimpleNamespace(allow_plan_completion=True)
    bridge = EvidenceProductBridge(phase, override=True)
    mixed = ModelResponse(parts=[ToolCallPart("agent__add_evidence", {}, "add"),
                                 ToolCallPart("agent__complete_plan_step", {}, "plan")])
    assert await bridge.after_model_request(None, request_context=None, response=mixed) is mixed
    assert not phase.allow_plan_completion
    await bridge.after_model_request(None, request_context=None,
                                     response=ModelResponse(parts=[TextPart("done")]))
    assert phase.allow_plan_completion


def test_failed_argument_retention_is_bounded():
    from cli_agent.native.evidence import _retainable_failed_evidence_args
    from cli_agent.runtime.product_phase import _bounded_plan_args
    assert _retainable_failed_evidence_args({"statement": "correct me", "source_refs": ["S99"]})
    assert not _retainable_failed_evidence_args({"statement": "x" * 8193})
    assert not _retainable_failed_evidence_args("{}" + " " * 8193)
    assert not _retainable_failed_evidence_args("invalid JSON")
    assert _bounded_plan_args({"steps": [{"id": "read", "status": "completed"}]})
    assert not _bounded_plan_args({"goal": "x" * 32769})
    assert not _bounded_plan_args("{}" + " " * 32769)
    assert not _bounded_plan_args("invalid JSON")


@pytest.mark.parametrize("overrides, omitted, expected", [
    ({"type": "ATTACKER-CONTROLLED-TYPE"}, [], "Allowed types: observation, calculation, hypothesis."),
    ({"source_refs": [["C1"]]}, [], "Invalid field 'source_refs'. Supply a list of source reference strings"),
    ({}, ["statement"], "Missing required field 'statement'. Supply the statement as a string."),
    ({"ATTACKER-CONTROLLED-FIELD": "ATTACKER-CONTROLLED-VALUE"}, [], "Use only parameters declared in the tool schema."),
])
def test_evidence_argument_feedback_uses_only_trusted_schema_hints(overrides, omitted, expected):
    from pydantic import BaseModel, ConfigDict, ValidationError
    from cli_agent.evidence.capability import EvidenceType
    from cli_agent.native.evidence import _evidence_argument_error

    class Arguments(BaseModel):
        model_config = ConfigDict(extra="forbid")
        id: str
        type: EvidenceType
        statement: str
        source_refs: list[str]

    payload = {"id": "reading", "type": "observation", "statement": "21 C",
               "source_refs": ["C1"], **overrides}
    for key in omitted:
        payload.pop(key)
    with pytest.raises(ValidationError) as exc:
        Arguments.model_validate(payload)
    result = _evidence_argument_error("agent__add_evidence", exc.value)
    assert result["status"] == "error"
    assert expected in result["reason"]
    assert "NOT executed" in result["message"]
    assert "ATTACKER-CONTROLLED" not in json.dumps(result)


def test_evidence_argument_feedback_is_bounded_even_for_many_invalid_fields():
    from pydantic import BaseModel, ValidationError
    from pydantic_ai import ModelRetry
    from cli_agent.native.evidence import _evidence_argument_error

    class Arguments(BaseModel):
        source_refs: list[str]

    with pytest.raises(ValidationError) as exc:
        Arguments.model_validate({"source_refs": [None] * 1000})
    result = _evidence_argument_error("agent__add_evidence", exc.value)
    assert result["reason"].count("Invalid field 'source_refs'") == 1
    assert len(json.dumps(result)) < 500
    generic = _evidence_argument_error("agent__add_evidence", ModelRetry("ATTACKER-CONTROLLED"))
    assert "JSON object matching the tool schema" in generic["reason"]
    assert "ATTACKER-CONTROLLED" not in json.dumps(generic)


def test_plan_completion_separates_same_spelled_evidence_id_and_tool_source():
    state = ProductEvidenceSession()
    source = state.register_result("read", tool_name="sensor__read", content="21 C")
    assert source == "S1"
    version = finding(state, "S1", status="supported")
    state.update_plan(plan())
    result = state.complete_plan_step({"step_id": "read", "evidence_ids": ["S1"], "source_refs": ["S1"]})
    assert result["plan"]["steps"][0]["evidence_ids"] == ["S1"]
    assert result["plan"]["steps"][0]["source_refs"] == ["S1"]
    assert state.plan["steps"][0]["evidence_refs"] == ["S1", version]
    assert state.protected_evidence_ids == {"S1"}


def test_plan_completion_unavailable_version_fails_without_modifying_plan(monkeypatch):
    state = ProductEvidenceSession()
    finding(state, "fact", status="supported")
    state.update_plan(plan())
    before = copy.deepcopy(state.plan)
    state.evidence_source_refs.clear()
    monkeypatch.setattr(state, "sync_evidence_sources", lambda: None)
    with pytest.raises(ValueError, match="Current evidence version unavailable"):
        state.complete_plan_step({"step_id": "read", "evidence_ids": ["fact"]})
    assert state.plan == before
    assert not state.protected_evidence_ids
