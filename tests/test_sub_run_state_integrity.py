"""Sub-run integration tests for coordinator state isolation and evidence promotion."""
from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from cli_agent.state import sub_runs
from cli_agent.state.product_evidence import ProductEvidenceSession


class Coordinator:
    def __init__(self):
        self._evidence_state = ProductEvidenceSession()
        self._sub_runs = []
        self._server_instructions = {}
        self._active_servers = set()
        self._tool_routes = {}
        self.model_client = SimpleNamespace(last_usage={"tokens": 2}, last_finish_reason="stop")

    def _model_tools(self):
        return [
            {"type": "function", "function": {"name": name}}
            for name in (
                "agent__start_sub_run", "agent__create_plan", "agent__update_plan", "agent__complete_plan_step",
                "agent__publish_artifact", "server__read",
            )
        ]

    def _main_tools_need_workspace_context(self, names):
        return False

    def _build_reference_context_message(self, *, knowledge, source_state=None):
        return None

    def _format_current_time(self, timestamp):
        return "2026-10-31T12:00:00Z"


def _coordinator_with_evidence():
    agent = Coordinator()
    parent = agent._evidence_state
    parent.update_plan({
        "goal": "Investigate source data",
        "steps": [{"id": "read", "description": "Read source", "status": "in_progress"}],
    })
    parent.register_result(
        "parent-call", tool_name="server__read",
        artifact_metadata={"workspace_path": "data/parent.json", "records_path": "/rows"},
    )
    parent.add_evidence({
        "id": "inherited", "type": "observation", "statement": "Original",
        "source_refs": ["S1"],
    })
    return agent


def _answer(status, evidence_ids):
    return json.dumps({
        "status": status, "summary": "Source reviewed",
        "evidence_ids": evidence_ids, "confidence": "high", "uncertainties": [],
    })


@pytest.mark.asyncio
async def test_sub_run_remaps_child_id_collision_and_restores_coordinator(monkeypatch):
    agent = _coordinator_with_evidence()
    parent = agent._evidence_state
    parent.register_result("other-parent-call", tool_name="server__read")
    parent.add_evidence({
        "id": "collision", "type": "observation", "statement": "Parent owns this ID",
        "source_refs": ["S2"],
    })
    original_parent = copy.deepcopy(parent.evidences)
    original_model = agent.model_client
    child_models = []

    async def child_loop(child_agent, **kwargs):
        assert kwargs["phase"] == "sub"
        assert child_agent.model_client is not original_model
        child_models.append(child_agent.model_client)
        local = child_agent._evidence_state
        assert local is not parent
        assert "inherited" in local.evidences
        assert "plan_step_id" not in local.evidences["inherited"]
        assert local.plan is None
        names = [tool["function"]["name"] for tool in kwargs["tools"]]
        assert "server__read" in names
        assert "agent__start_sub_run" not in names
        assert "agent__update_plan" not in names
        assert "agent__create_plan" not in names
        assert "agent__complete_plan_step" not in names
        assert "agent__publish_artifact" not in names
        local.register_result("child-call", tool_name="server__read", content="Child calculation input")
        local.add_evidence({
            "id": "collision", "type": "calculation", "statement": "Child calculation",
            "source_refs": ["S3"],
        })
        return _answer("completed", ["collision"])

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    result = await sub_runs.execute_sub_run(
        agent, {
            "task": "Calculate a verifiable, narrowly scoped source result", "skills": [],
            "plan_step_id": "read", "evidence_ids": ["inherited"],
        },
        coordinator_messages=[{
            "role": "assistant",
            "tool_calls": [{"id": "main-call", "function": {"name": "server__read"}}],
        }],
    )
    assert len(child_models) == 1
    assert agent.model_client is original_model
    assert agent._evidence_state is parent
    assert not hasattr(agent, "_coordinator_evidence_state")
    assert parent.evidences["inherited"] == original_parent["inherited"]
    assert parent.evidences["collision"] == original_parent["collision"]
    promoted_id, = result["evidence_ids"]
    assert promoted_id != "collision"
    assert promoted_id.startswith("sub-")
    assert parent.evidences[promoted_id]["statement"] == "Child calculation"
    assert "plan_step_id" not in parent.evidences[promoted_id]
    assert parent.evidences[promoted_id]["tool_calls"][0]["call_id"] == "child-call"
    assert "child-call" not in parent.compacted
    assert parent.tool_results["child-call"]["source_ref"] == "S3"
    assert agent._sub_runs[0]["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["blocked", "failed"])
async def test_blocked_or_failed_child_never_promotes_local_findings(monkeypatch, status):
    agent = _coordinator_with_evidence()
    parent = agent._evidence_state
    before = copy.deepcopy(parent.snapshot())
    original_model = agent.model_client

    async def child_loop(child_agent, **kwargs):
        local = child_agent._evidence_state
        local.register_result("child-call", tool_name="server__read", content="Child calculation input")
        local.add_evidence({
            "id": "child-only", "type": "observation", "statement": "Not promoted",
            "source_refs": ["S2"],
        })
        return _answer(status, ["child-only"])

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    result = await sub_runs.execute_sub_run(
        agent, {"task": "Inspect external source and report inability to verify", "skills": []},
    )
    assert result["evidence_ids"] == []
    assert parent.snapshot() == before
    assert agent.model_client is original_model
    assert agent._evidence_state is parent
    assert agent._sub_runs[0]["status"] == status


@pytest.mark.asyncio
async def test_evidence_budget_rejection_is_atomic_and_restores_parent(monkeypatch):
    agent = _coordinator_with_evidence()
    parent = agent._evidence_state
    original_model = agent.model_client
    original = copy.deepcopy(parent.snapshot())

    async def child_loop(child_agent, **kwargs):
        local = child_agent._evidence_state
        local.register_result("child-call", tool_name="server__read", content="Child calculation input")
        local.add_evidence({
            "id": "child-fact", "type": "observation", "statement": "Valid child finding",
            "source_refs": ["S2"],
        })
        return _answer("completed", ["child-fact"])

    def reject_budget(candidate):
        # The coordinator is restored before evidence is transferred.
        assert agent._evidence_state is parent
        assert agent.model_client is original_model
        assert "child-fact" in candidate
        raise ValueError("Evidence budget exceeded")

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    monkeypatch.setattr(parent, "_check_budget", reject_budget)
    with pytest.raises(ValueError, match="Evidence budget exceeded"):
        await sub_runs.execute_sub_run(
            agent, {"task": "Analyze one candidate and save a verified observation", "skills": []},
        )
    assert parent.snapshot() == original
    assert agent._sub_runs[0]["status"] == "failed"
    assert agent.model_client is original_model
    assert agent._evidence_state is parent
    assert not hasattr(agent, "_coordinator_evidence_state")


@pytest.mark.asyncio
async def test_model_exception_restores_parent_state_even_if_child_mutates_it(monkeypatch):
    agent = _coordinator_with_evidence()
    parent = agent._evidence_state
    previous_model = agent.model_client
    before = copy.deepcopy(parent.snapshot())

    async def child_loop(child_agent, **kwargs):
        child_agent._evidence_state.register_result("uncommitted", tool_name="server__read")
        raise RuntimeError("model disconnected")

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    with pytest.raises(RuntimeError, match="model disconnected"):
        await sub_runs.execute_sub_run(
            agent, {"task": "Inspect one evidence source and provide a bounded result", "skills": []},
        )
    assert agent.model_client is previous_model
    assert agent._evidence_state is parent
    assert parent.snapshot() == before
    assert agent._sub_runs[0]["status"] == "failed"



@pytest.mark.asyncio
async def test_context_aliases_shared_but_sources_isolated_across_failed_child(monkeypatch):
    agent = _coordinator_with_evidence()
    parent = agent._evidence_state
    assert parent.register_context("file", "parent", "private context") == "C1"
    refs = []

    async def child_loop(child_agent, **kwargs):
        local = child_agent._evidence_state
        assert "C1" not in local.active_context_refs
        ref = local.register_context("file", "child", "context version")
        refs.append(ref)
        assert ref == "C2"
        local.add_evidence({"id": "child", "type": "observation",
                            "statement": "Child finding", "source_refs": [ref]})
        local.sync_evidence_sources()
        assert local.evidence_source_refs["child"] == "E1"
        return _answer("blocked", [])

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    result = await sub_runs.execute_sub_run(
        agent, {"task": "Review a narrowly scoped context and report a blocker", "skills": []},
    )
    assert result["evidence_ids"] == []
    assert refs == ["C2"]
    assert all(source.get("source_ref") != "C2" for source in parent.tool_results.values())
    assert parent.register_context("file", "parent", "updated context") == "C3"
    assert parent.register_context("file", "child", "context version") == "C2"
    parent.sync_evidence_sources()
    assert parent.evidence_source_refs["inherited"] == "E2"


@pytest.mark.asyncio
async def test_sub_run_receives_original_user_sources_not_generated_task(monkeypatch):
    agent = _coordinator_with_evidence()
    parent = agent._evidence_state
    parent.user_message_for_model("Unrelated older message")
    parent.user_message_for_model("Earlier relevant pairing")
    parent.add_evidence({"id": "pairing", "type": "observation",
                         "statement": "User reported pairing",
                         "source_refs": ["C2"]})
    parent.user_message_for_model("Current user request", current=True)
    async def child_loop(child_agent, **kwargs):
        local = child_agent._evidence_state
        task = json.loads(kwargs["messages"][-1]["content"])
        assert task["user_message_sources"] == [
            {"source_ref": "C2", "content": "Earlier relevant pairing"},
            {"source_ref": "C3", "content": "Current user request"},
        ]
        assert "C1" not in local.active_context_refs
        assert {"C2", "C3"} <= local.active_context_refs
        assert all("Generated task" not in value for value in local.source_payloads.values())
        local.add_evidence({"id": "child", "type": "hypothesis",
                            "statement": "Conditional result",
                            "source_refs": ["C2", "C3"]})
        return _answer("completed", ["child"])

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    result = await sub_runs.execute_sub_run(
        agent, {"task": "Generated task for the scoped analysis", "skills": [],
                "plan_step_id": "read", "evidence_ids": ["pairing"]},
    )
    promoted = parent.evidences[result["evidence_ids"][0]]
    assert [s["source_ref"] for s in promoted["tool_calls"]] == ["C2", "C3"]


@pytest.mark.asyncio
async def test_sub_run_receives_textual_image_extraction_without_original_pixels(monkeypatch):
    from cli_agent.models.image_input import ImageAttachment, normalize_images
    from cli_agent.runtime.image_extraction import ImageContext
    from cli_agent.context.source_references import reference_context_catalog

    agent = _coordinator_with_evidence()
    parent = agent._evidence_state
    images = normalize_images([ImageAttachment("image/png", b"\x89PNG\r\n\x1a\nimage")])
    archive = ImageContext()
    refs = archive.archive(images)
    archive.remember(refs, "Current screenshot", "Error 42 is visible.", "vision")
    message = parent.user_message_for_model("Current screenshot", current=True)

    def reference_context(*, knowledge, source_state=None):
        payload = archive.payload()
        payload["context_source_refs"] = reference_context_catalog(source_state, payload)
        return json.dumps(payload)

    agent._build_reference_context_message = reference_context

    async def child_loop(child_agent, **kwargs):
        task = json.loads(kwargs["messages"][-1]["content"])
        assert task["user_message_sources"][0]["content"] == "Current screenshot"
        assert not any(m.get("images") for m in kwargs["messages"])
        context = json.loads(kwargs["messages"][1]["content"])
        assert context["image_extractions"][0]["extracted_text"] == "Error 42 is visible."
        image_source_ref = context["context_source_refs"][0]["source_ref"]
        child_agent._evidence_state.add_evidence({"id": "child", "type": "hypothesis",
                                                 "statement": "Conditional result",
                                                 "source_refs": [image_source_ref]})
        return _answer("completed", ["child"])

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    result = await sub_runs.execute_sub_run(agent, {
        "task": "Generated task for screenshot analysis", "skills": [],
        "plan_step_id": "read",
    }, coordinator_messages=[message])
    assert result["evidence_ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize("standalone", [False, True])
async def test_cancelled_sub_run_restores_bindings_and_retains_terminal_diagnostics(monkeypatch, standalone):
    agent = _coordinator_with_evidence()
    parent = agent._evidence_state
    model = agent.model_client
    agent._skills = None  # preserve explicit None, unlike an absent attribute
    agent._coordinator_evidence_state = None
    prior_refs = agent._sub_run_artifact_refs = {"existing"}
    agent._request_tool_calls = 2
    before = copy.deepcopy(parent.snapshot())
    entered = asyncio.Event()

    checkpoints = []

    def checkpoint(event):
        run = agent._sub_runs[-1]
        checkpoints.append((event, run["status"], bool(run["messages"]), agent._evidence_state is parent))

    agent._debug_context_checkpoint = checkpoint

    async def child_loop(child_agent, **kwargs):
        assert child_agent._coordinator_evidence_state is parent
        assert child_agent.model_client is not model
        assert child_agent._sub_run_artifact_refs == set()
        child_agent._evidence_state.register_result("uncommitted", tool_name="server__read")
        child_agent._skills = object()
        child_agent._sandbox_tools = object()
        child_agent._request_tool_calls += 1
        entered.set()
        await asyncio.Event().wait()

    async def standalone_runner(**kwargs):
        return await child_loop(agent, **kwargs)

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    task = asyncio.create_task(sub_runs.execute_sub_run(
        agent, {"task": "Investigate a source until the run is cancelled.", "skills": []},
        phase_runner=standalone_runner if standalone else None,
    ))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        record = agent._sub_runs[0]
        assert record["status"] == "running"
        assert record["evidence_state"] is agent._evidence_state
        assert checkpoints == [("sub.started", "running", True, False)]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert agent._evidence_state is parent
    assert agent.model_client is model
    assert agent._coordinator_evidence_state is None
    assert agent._sub_run_artifact_refs is prior_refs
    assert agent._skills is None
    assert not hasattr(agent, "_sandbox_tools")
    assert parent.snapshot() == before
    assert agent._request_tool_calls == 3  # task-wide work is not rolled back
    assert record["status"] == "failed"
    assert "uncommitted" in record["evidence_state"].tool_results
    assert "uncommitted" not in parent.tool_results
    assert checkpoints[-1] == ("sub.finished", "failed", True, True)


@pytest.mark.asyncio
async def test_sub_run_setup_failure_does_not_leave_running_record(monkeypatch):
    agent = _coordinator_with_evidence()
    parent = agent._evidence_state

    class UncopyableModel:
        def __copy__(self):
            raise RuntimeError("model setup failed")

    model = agent.model_client = UncopyableModel()

    async def unexpected_run(*args, **kwargs):
        pytest.fail("A failed scope setup must never run the child")

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", unexpected_run)
    with pytest.raises(RuntimeError, match="model setup failed"):
        await sub_runs.execute_sub_run(
            agent, {"task": "Investigate a source with an unavailable model.", "skills": []},
        )
    assert agent.model_client is model
    assert agent._evidence_state is parent
    assert not hasattr(agent, "_coordinator_evidence_state")
    assert not hasattr(agent, "_sub_run_artifact_refs")
    assert agent._sub_runs[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_sub_run_rejects_recursive_entry_without_disturbing_active_scope(monkeypatch):
    agent = _coordinator_with_evidence()
    parent = agent._evidence_state

    async def child_loop(child_agent, **kwargs):
        local = child_agent._evidence_state
        with pytest.raises(ValueError, match="cannot delegate"):
            await sub_runs.execute_sub_run(
                child_agent,
                {"task": "Attempt to start a second delegated work package.", "skills": []},
            )
        assert child_agent._evidence_state is local
        assert child_agent._coordinator_evidence_state is parent
        assert len(child_agent._sub_runs) == 1
        return _answer("blocked", [])

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    result = await sub_runs.execute_sub_run(
        agent, {"task": "Investigate one independently delegated work package.", "skills": []},
    )
    assert result["status"] == "blocked"
    assert agent._evidence_state is parent
    assert len(agent._sub_runs) == 1
    assert agent._sub_runs[0]["status"] == "blocked"

@pytest.mark.parametrize("specified", [None, ""])
def test_sub_run_without_plan_accepts_omitted_or_empty_step(specified):
    agent = Coordinator()
    args = {"task": "Check the selected user observation", "skills": []}
    if specified is not None:
        args["plan_step_id"] = specified
    assert sub_runs._validate_request(agent, args).plan_step_id is None


def test_sub_run_step_still_requires_existing_id_when_supplied():
    agent = Coordinator()
    args = {"task": "Check the selected user observation", "skills": [], "plan_step_id": "read"}
    with pytest.raises(ValueError, match="no coordinator plan exists"):
        sub_runs._validate_request(agent, args)
    agent = _coordinator_with_evidence()
    assert sub_runs._validate_request(agent, args).plan_step_id == "read"
    for invalid in ("", "invented"):
        with pytest.raises(ValueError, match="existing coordinator step ID"):
            sub_runs._validate_request(agent, {**args, "plan_step_id": invalid})


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_kind", ["legacy_output", "budget", "runtime", "cancellation"])
async def test_recovery_only_promotes_supported_new_findings_after_output_exhaustion(monkeypatch, fail_kind):
    from cli_agent.runtime.agent_conversation import MAX_RESPONSE_FORMAT_REPAIRS

    agent = _coordinator_with_evidence()
    parent = agent._evidence_state
    parent.evidences["inherited"]["validation_status"] = "supported"
    original_plan = copy.deepcopy(parent.plan)
    original_parent = copy.deepcopy(parent.evidences)
    before = parent.snapshot()
    calls = 0

    async def child_loop(child_agent, **kwargs):
        nonlocal calls
        calls += 1
        local = child_agent._evidence_state
        if calls == 1:
            local.register_result("child-call", tool_name="server__read", content="Child input")
            for key, status in (("supported", "supported"), ("unchecked", None),
                                ("user", "user_provided"), ("rejected", "contradicted")):
                local.add_evidence({"id": key, "type": "observation",
                                    "statement": f"Child {key}", "source_refs": ["S2"]})
                if status:
                    local.evidences[key]["validation_status"] = status
        if fail_kind == "runtime":
            raise RuntimeError("Backend unavailable")
        if fail_kind == "cancellation":
            raise asyncio.CancelledError
        return "Invalid final output with invented details"

    def reject_budget(candidate):
        assert agent._evidence_state is parent
        raise ValueError("Evidence budget exceeded")

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    if fail_kind == "budget":
        monkeypatch.setattr(parent, "_check_budget", reject_budget)
    args = {"task": "Inspect source and report a verified result", "skills": [],
            "plan_step_id": "read", "evidence_ids": ["inherited"]}
    if fail_kind == "legacy_output":
        result = await sub_runs.execute_sub_run(agent, args)
        assert result["status"] == "partial"
        assert result["evidence_ids"] == ["supported"]
        assert result["confidence"] == "low"
        assert "invented" not in result["summary"]
        assert parent.evidences["supported"]["validation_status"] == "supported"
        assert set(parent.evidences) == {"inherited", "supported"}
        assert parent.evidences["inherited"] == original_parent["inherited"]
        assert agent._sub_runs[0]["status"] == "partial"
        assert calls == MAX_RESPONSE_FORMAT_REPAIRS + 1
    else:
        expected = {"budget": ValueError, "runtime": RuntimeError,
                    "cancellation": asyncio.CancelledError}[fail_kind]
        with pytest.raises(expected):
            await sub_runs.execute_sub_run(agent, args)
        assert parent.snapshot() == before
        assert agent._sub_runs[0]["status"] == "failed"
    assert parent.plan == original_plan
    assert agent._evidence_state is parent
