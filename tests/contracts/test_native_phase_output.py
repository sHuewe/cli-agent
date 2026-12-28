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


@pytest.mark.parametrize("invalid", [
    '{"plan":null}',  # valid JSON as text is not a native output
    calls(call(FINAL, '{"plan":')),  # malformed raw arguments must not become {}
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
        assert req["tool_choice"] == "required"
        schema = next(t["function"]["parameters"] for t in req["tools"] if t["function"]["name"] == FINAL)
        assert schema["required"] == ["plan"]
        return invalid

    def repair(req):
        assert offered(req) == {FINAL}
        assert contains(req, "satisfying the phase contract")
        if isinstance(invalid, dict):
            previous_call = invalid["tool_calls"][0]["id"]
            assert any(m["role"] == "tool" and m["tool_call_id"] == previous_call
                       for m in req["messages"])
        return calls(call(FINAL, {"plan": None}))

    def main(req):
        assert FINAL not in offered(req)
        assert not contains(req, "satisfying the phase contract")
        return "finished"

    contract.provider.script(first, repair, main)
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        result = await agent.ask("Prepare only")
        assert result.answer == "finished"
        assert FINAL not in {t.name for t in await agent.list_tools()}
    assert approvals == []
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
