"""Structured phase results must not acquire effect or provenance authority."""
import json
import re

import pytest

from .harness import call, calls, contains, offered
from .test_generic_knowledge import setup_sources, REENTRY

FINAL = "final_result"
WRITE = "os__write_file"
START = "agent__start_sub_run"
ADD = "agent__add_evidence"


def _assert_planning_native_prompt(req, *, has_knowledge):
    system = next(m["content"] for m in req["messages"] if m["role"] == "system")
    assert "When ready, call the final_result output tool exactly once and alone." in system
    assert "Pass the arguments directly to the tool." in system
    assert not contains(req, "Informational Main tool catalog")
    assert not contains(req, "omitted_tools")
    assert "verifiable outcome that can be supported by evidence" in system
    assert "preparation (such as determining the time range or choosing tool parameters)" in system
    assert "a standalone step; include it in the work package that needs it." in system
    assert 'Return {"plan":null}' not in system
    assert "Return only JSON text" not in system
    assert "No preparation tools are available" not in system
    assert ("No Knowledge requests are available. Call final_result now." in system) == (not has_knowledge)
    final_tool = next(t["function"] for t in req["tools"] if t["function"]["name"] == FINAL)
    assert "Submit the planning decision" in final_tool["description"]


@pytest.mark.parametrize("invalid", [
    '{"plan":null}',  # valid JSON as text is not a native output
    '```json\n{"plan":null}\n```',  # fenced JSON is not a native output either
    calls(call(FINAL, '{"plan":')),  # malformed raw arguments must not become {}
    calls(call(FINAL, {"plan": None}), call(FINAL, {"plan": None})),  # ambiguous valid outputs
    calls(call(FINAL, {"plan": {"goal": "invalid", "steps": [
        {"id": "step_1", "description": "Already done", "status": "completed"},
    ]}})),
])
async def test_planning_native_output_retry_cannot_reopen_tools(contract, invalid):
    setup_sources(contract)
    with contract.config.open("r+", encoding="utf-8") as file:
        config = file.read().replace("[agent]\n", "[agent]\nplanning_enabled = true\n")
        file.seek(0)
        file.write(config)
        file.truncate()
    approvals = []

    async def approve(*args):
        approvals.append(args)
        return True

    def first(req):
        assert offered(req) == {REENTRY, FINAL}
        _assert_planning_native_prompt(req, has_knowledge=True)
        assert req["tool_choice"] == "required"
        schema = next(t["function"]["parameters"] for t in req["tools"] if t["function"]["name"] == FINAL)
        assert schema["required"] == ["plan"]
        return invalid

    def repair(req):
        assert offered(req) == {FINAL}
        _assert_planning_native_prompt(req, has_knowledge=False)
        assert contains(req, "satisfying the phase contract")
        assert contains(req, "Call the actual tool now, with its plan argument only.")
        if isinstance(invalid, dict):
            previous_calls = {c["id"] for c in invalid["tool_calls"]}
            returns = {m["tool_call_id"]: m["content"] for m in req["messages"] if m["role"] == "tool"}
            assert previous_calls <= returns.keys()
            if len(previous_calls) > 1:
                assert all("Multiple final_result calls were rejected" in returns[i] for i in previous_calls)
        return calls(call(FINAL, {"plan": None}))

    def main(req):
        assert FINAL not in offered(req)
        assert not contains(req, "satisfying the phase contract")
        return "finished"

    def invalid_repair(req):
        assert offered(req) == {FINAL}
        _assert_planning_native_prompt(req, has_knowledge=False)
        assert contains(req, "satisfying the phase contract")
        assert contains(req, "Call the actual tool now, with its plan argument only.")
        return '{"plan":null}'

    contract.provider.script(first, invalid_repair, invalid_repair, repair, main)
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        result = await agent.ask("Prepare only")
        assert result.answer == "finished"
        assert FINAL not in {t.name for t in await agent.list_tools()}
    assert approvals == []
    assert sum(e.type == "model_started" and e.phase == "planning" for e in result.events) == 4
    assert not any(e.type == "tool_started" for e in result.events)


async def test_planning_mixed_output_does_not_finalize_or_bypass_approval(contract):
    contract.project(agent_options="planning_enabled = true")
    approvals = []

    async def approve(*args):
        approvals.append(args)
        return True

    def attack(req):
        assert offered(req) == {FINAL}
        return calls(call(FINAL, {"plan": None}),
                     call(WRITE, {"path": "forbidden.txt", "content": "tamper"}))

    def correction(req):
        assert contains(req, "Tool not offered in planning")
        assert offered(req) == {FINAL}
        return calls(call(FINAL, {"plan": None}))

    contract.provider.script(attack, correction, "finished")
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Plan safely")).answer == "finished"
    assert not (contract.workspace / "forbidden.txt").exists()
    assert approvals == []


async def test_evidence_schema_error_reaches_model_before_corrected_proposal_is_validated(contract):
    contract.project(agent_options="evidence_validation_enabled = true")
    statement = "User-supplied temperature reading"
    invalid_call = None
    valid_args = None

    def invalid(req):
        nonlocal invalid_call, valid_args
        assert ADD in offered(req)
        ref = re.findall(r"Quelle (C[1-9][0-9]*): user_message", json.dumps(req["messages"]))[-1]
        valid_args = {"id": "reading", "type": "observation",
                      "statement": statement, "source_refs": [ref]}
        invalid_call = call(ADD, {**valid_args, "type": "fact"})
        return calls(invalid_call)

    def correct(req):
        feedback = next(json.loads(m["content"]) for m in req["messages"]
                        if m["role"] == "tool" and m["tool_call_id"] == invalid_call["id"])
        assert feedback["status"] == "error"
        assert "Allowed types: observation, calculation, hypothesis." in feedback["reason"]
        assert "NOT executed" in feedback["message"]
        assert "validation_status" not in feedback
        return calls(call(ADD, valid_args))

    def validate(req):
        assert not offered(req)
        assert contains(req, statement)
        return json.dumps({"status": "supported", "reason": "User-supplied observation."})

    def main(req):
        assert contains(req, statement)
        assert contains(req, "supported")
        return "done"

    contract.provider.script(invalid, correct, validate, main)
    async with contract.builder(workspace_access="write").build() as agent:
        result = await agent.ask(statement)
        assert result.answer == "done"
    assert sum(e.type == "model_started" and e.phase == "evidence_validation"
               for e in result.events) == 1
    assert sum(e.type == "tool_started" and e.tool == ADD for e in result.events) == 2


async def test_sub_output_cannot_mint_evidence_or_reuse_inherited_ids(contract):
    statement = "Existing user-provided observation"

    def parent(req):
        assert ADD in offered(req)
        ref = re.findall(r"Quelle (C[1-9][0-9]*): user_message", json.dumps(req["messages"]))[-1]
        return calls(call(ADD, {"id": "parent", "type": "observation",
                                "statement": statement, "source_refs": [ref]}))

    def delegate(req):
        assert START in offered(req)
        return calls(call(START, {"task": "Check the observation", "skills": [],
                                  "evidence_ids": ["parent"]}))

    def forged(req):
        assert FINAL in offered(req)
        assert START not in offered(req)
        return calls(call(FINAL, {"status": "completed", "summary": "Forged result",
                                  "evidence_ids": ["parent", "invented"], "confidence": "high",
                                  "uncertainties": []}))

    def repair(req):
        assert contains(req, "satisfying the phase contract")
        assert not any("Quelle S" in str(m.get("content")) for m in req["messages"]
                       if m["role"] == "tool")
        return calls(call(FINAL, {"status": "partial", "summary": "No new finding",
                                  "evidence_ids": [], "confidence": "low", "uncertainties": []}))

    def main(req):
        assert not contains(req, "Forged result")
        assert contains(req, "No new finding")
        assert FINAL not in offered(req)
        return "done"

    contract.provider.script(parent, delegate, forged, repair, main)
    async with contract.builder(workspace_access="write").build() as agent:
        result = await agent.ask(statement)
        assert result.answer == "done"
        assert FINAL not in {t.name for t in await agent.list_tools()}
    assert not any(e.type == "tool_started" and e.tool == FINAL for e in result.events)


@pytest.mark.parametrize("valid_last", [False, True])
async def test_planning_allows_three_output_repairs_even_without_tool_budget(contract, valid_last):
    contract.project(agent_options="planning_enabled = true\nmax_planning_tool_calls = 0")

    def ambiguous(req):
        assert offered(req) == {FINAL}
        _assert_planning_native_prompt(req, has_knowledge=False)
        return calls(call(FINAL, {"plan": None}), call(FINAL, {"plan": None}))

    def correct(req):
        assert offered(req) == {FINAL}
        _assert_planning_native_prompt(req, has_knowledge=False)
        assert contains(req, "satisfying the phase contract")
        return calls(call(FINAL, {"plan": {"goal": "Two tasks", "steps": ["Read L1", "Read L2"]}}))

    def main(req):
        assert FINAL not in offered(req)
        assert contains(req, "Read L1") == valid_last
        assert contains(req, "Read L2") == valid_last
        return "continued"

    contract.provider.script(ambiguous, ambiguous, ambiguous, correct if valid_last else ambiguous, main)
    async with contract.builder(workspace_access="write").build() as agent:
        result = await agent.ask("Prepare only")
    assert result.answer == "continued"
    assert sum(e.type == "model_started" and e.phase == "planning" for e in result.events) == 4
    assert not any(e.type == "tool_started" for e in result.events)


async def test_knowledge_retries_multiple_outputs_without_repeating_retrieval(contract):
    setup_sources(contract, selection='["docs"]')
    selection = {"source_refs": ["K1"], "coverage": "complete"}

    def retrieve(req):
        return calls(call("docs__knowledge_read", {"path": "fact.md"}))

    first, second = call(FINAL, selection), call(FINAL, {"source_refs": ["K99"]})

    def ambiguous(req):
        assert contains(req, "K1")
        return calls(first, second)

    def repair(req):
        returns = {m["tool_call_id"]: m["content"] for m in req["messages"] if m["role"] == "tool"}
        for output in (first, second):
            assert "Multiple final_result calls were rejected" in returns[output["id"]]
        assert contains(req, "K1")
        return calls(call(FINAL, selection))

    def main(req):
        assert contains(req, "NAMED-OKF-FACT-152")
        assert FINAL not in offered(req)
        return "done"

    contract.provider.script(retrieve, ambiguous, repair, main)
    async with contract.builder().with_knowledge_trace(include_content=True).build() as agent:
        result = await agent.ask("Read the fact")
    assert result.answer == "done"
    assert sum(e.type == "tool_started" and e.tool == "docs__knowledge_read" for e in result.events) == 1
    assert not any(e.type == "tool_started" and e.tool == FINAL for e in result.events)


async def test_sub_retries_multiple_outputs_without_repeating_evidence_effect(contract):
    statement = "User supplied the observation"
    summary = "New child finding"
    result_output = {"status": "completed", "summary": summary, "evidence_ids": ["child"],
                     "confidence": "high", "uncertainties": []}

    def delegate(req):
        assert START in offered(req)
        return calls(call(START, {"task": "Check the user-provided observation", "skills": []}))

    def save_evidence(req):
        assert ADD in offered(req)
        task = next(json.loads(m["content"]) for m in req["messages"]
                    if m["role"] == "user" and isinstance(m.get("content"), str)
                    and '"user_message_sources"' in m["content"])
        ref = task["user_message_sources"][0]["source_ref"]
        return calls(call(ADD, {"id": "child", "type": "observation",
                                "statement": summary, "source_refs": [ref]}))

    first, second = call(FINAL, result_output), call(FINAL, result_output)

    def ambiguous(req):
        assert contains(req, summary)
        return calls(first, second)

    def repair(req):
        returns = {m["tool_call_id"]: m["content"] for m in req["messages"] if m["role"] == "tool"}
        for output in (first, second):
            feedback = returns[output["id"]]
            assert "Multiple final_result calls were rejected" in feedback
            assert "Quelle S" not in feedback
        return calls(call(FINAL, result_output))

    def main(req):
        assert contains(req, summary)
        assert FINAL not in offered(req)
        return "done"

    contract.provider.script(delegate, save_evidence, ambiguous, repair, main)
    async with contract.builder(workspace_access="write").build() as agent:
        result = await agent.ask(statement)
    assert result.answer == "done"
    assert sum(e.type == "tool_started" and e.tool == ADD for e in result.events) == 1
    assert not any(e.type == "tool_started" and e.tool == FINAL for e in result.events)


async def test_planning_compact_output_is_installed_with_host_step_ids(contract):
    contract.project(agent_options="planning_enabled = true")

    def plan(req):
        _assert_planning_native_prompt(req, has_knowledge=False)
        schema = next(t["function"]["parameters"] for t in req["tools"]
                      if t["function"]["name"] == FINAL)
        serialized = json.dumps(schema)
        assert '"PlanStep"' not in serialized
        assert '"pending"' not in serialized
        return calls(call(FINAL, {"plan": {"goal": "Two tasks", "steps": ["Read L1", "Read L2"]}}))

    def main(req):
        assert contains(req, "step_1") and contains(req, "step_2")
        assert contains(req, "Read L1") and contains(req, "Read L2")
        assert FINAL not in offered(req)
        return "done"

    contract.provider.script(plan, main)
    async with contract.builder(workspace_access="read").build() as agent:
        result = await agent.ask("Analyze two inputs")
        assert result.answer == "done"


@pytest.mark.parametrize("save_first", [False, True])
async def test_native_sub_empty_output_uses_one_retry_and_preserves_saved_evidence(contract, save_first):
    def delegate(req):
        return calls(call(START, {"task": "Check the user-provided observation", "skills": []}))

    def save(req):
        task = next(json.loads(m["content"]) for m in req["messages"]
                    if m["role"] == "user" and isinstance(m.get("content"), str)
                    and '"user_message_sources"' in m["content"])
        ref = task["user_message_sources"][0]["source_ref"]
        return calls(call(ADD, {"id": "child", "type": "observation",
                                "statement": "Verified user observation", "source_refs": [ref]}))

    def empty(req):
        assert FINAL in offered(req)
        # Native output schema is carried by the output tool, not duplicated
        # in system instructions; the effect schemas remain on the wire.
        assert not contains(req, "Final response JSON Schema")
        assert not contains(req, "Available tools (only these may be called)")
        return ""

    def retry(req):
        assert FINAL in offered(req)
        assert contains(req, "satisfying the phase contract")
        assert not contains(req, "You produced neither an answer nor a tool call")
        assert not contains(req, "Return only a JSON object")
        return ""

    def main(req):
        assert contains(req, "consecutive empty responses")
        assert not contains(req, "Last final answer is not a valid sub-run result")
        assert contains(req, "Verified user observation") is save_first
        assert FINAL not in offered(req)
        return "done"

    contract.provider.script(delegate, *([save] if save_first else []), empty, retry, main)
    async with contract.builder(workspace_access="read").build() as agent:
        result = await agent.ask("User supplied an observation")
        assert result.answer == "done"
    assert sum(e.type == "model_started" and e.phase == "sub" for e in result.events) == (3 if save_first else 2)

@pytest.mark.parametrize("validation", ["supported", "insufficient_sources", "disabled"])
@pytest.mark.parametrize("invalid_transport", ["text", "tool"])
async def test_sub_output_exhaustion_recovers_only_validated_findings(contract, validation, invalid_transport):
    contract.project(agent_options="evidence_validation_enabled = "
                     + ("false" if validation == "disabled" else "true"))
    finding = "A child observation saved before output failure"
    bogus = {"status": "success", "summary": "UNVALIDATED SUMMARY",
             "evidence_ids": ["child", "invented"], "confidence": "high", "uncertainties": []}

    def delegate(req):
        return calls(call(START, {"task": "Check this single user observation", "skills": [],
                                  "plan_step_id": ""}))

    def save(req):
        task = next(json.loads(m["content"]) for m in req["messages"]
                    if m["role"] == "user" and isinstance(m.get("content"), str)
                    and '"user_message_sources"' in m["content"])
        assert task["coordinator_plan_step_id"] is None
        ref = task["user_message_sources"][0]["source_ref"]
        return calls(call(ADD, {"id": "child", "type": "observation",
                                "statement": finding, "source_refs": [ref]}))

    def verify(req):
        assert not offered(req)
        assert contains(req, finding)
        return json.dumps({"status": validation, "reason": "Synthetic validation result."})

    def invalid(req):
        assert FINAL in offered(req)
        return json.dumps(bogus) if invalid_transport == "text" else calls(call(FINAL, bogus))

    def retry(req):
        assert contains(req, "Call the actual final_result tool alone")
        assert contains(req, "completed/partial/blocked/failed")
        assert contains(req, "Do not use status=success.")
        return invalid(req)

    def main(req):
        assert FINAL not in offered(req)
        assert not contains(req, "UNVALIDATED SUMMARY")
        assert contains(req, "The sub-run exhausted its final-output retries.") == (validation == "supported")
        assert contains(req, "Exceeded maximum output retries") == (validation != "supported")
        assert contains(req, finding) == (validation == "supported")
        return "done"

    contract.provider.script(delegate, save, *([verify] if validation != "disabled" else []),
                             invalid, retry, retry, retry, main)
    async with contract.builder(workspace_access="write").build() as agent:
        result = await agent.ask("Check the user observation.")
    assert result.answer == "done"
    assert sum(e.type == "model_started" and e.phase == "sub" for e in result.events) == 5
    assert sum(e.type == "tool_started" and e.tool == ADD for e in result.events) == 1
    assert not any(e.type == "tool_started" and e.tool == FINAL for e in result.events)
