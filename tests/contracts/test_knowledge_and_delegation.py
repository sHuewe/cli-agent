"""Real OKF retrieval and sub-run isolation via the SDK."""
from __future__ import annotations

import json
import re

from .harness import call, calls, contains, offered

READ = "okf__knowledge_read"
REENTRY = "knowledge_reentry__request_additional_knowledge"
SECRET = "OUTSIDE-KNOWLEDGE-MARKER-913"
FACT = "VERIFIED-OKF-FACT-913"


def setup_repository(contract):
    directory = contract.root / "knowledge"
    directory.mkdir()
    (directory / "index.md").write_text("[Contract concept](concept.md)\n", encoding="utf-8")
    (directory / "concept.md").write_text(
        "---\ntype: concept\ntitle: Contract concept\n---\n" + FACT + "\n", encoding="utf-8")
    (contract.root / "outside.md").write_text(SECRET, encoding="utf-8")
    contract.project(extra=f'[okf]\nrepository = {json.dumps(str(directory))}\nrequired = true\n')


def message_text(request):
    return "\n".join(str(m.get("content") or "") for m in request["messages"] if m.get("role") != "system")


def select_concept(req):
    # The wire protocol exposes host-issued reference tokens. Extract the
    # actual one received from the real read; never invent a candidate.
    assert contains(req, FACT)
    assert not contains(req, SECRET)
    token = re.search(r"OKFSEL-[A-Za-z0-9_-]+", message_text(req))
    assert token
    return json.dumps({
        "found_content": True, "selected_okf_tokens": [token.group()],
        "warnings": [], "reason_code": "selected", "coverage": "complete",
        "covered_aspects": ["contract concept"], "open_questions": [],
    })


def read_concept(req):
    assert READ in offered(req)
    assert not contains(req, SECRET)
    # Choose the navigation ref in the actual root index.
    ref = re.search(r'"ref"\s*:\s*"(N[0-9]+)"', message_text(req))
    assert ref
    return calls(call(READ, {"ref": ref.group(1)}))


async def test_okf_selection_is_grounded_and_reentry_respects_shared_budget(contract):
    setup_repository(contract)

    def try_escape(req):
        assert READ in offered(req)
        return calls(call(READ, {"ref": "../outside.md"}))

    def additional(req):
        assert contains(req, FACT)
        assert not contains(req, SECRET)
        assert REENTRY in offered(req)
        return calls(call(REENTRY, {"question": "Find another detail about the concept"}))

    def no_further_reentry(req):
        assert REENTRY not in offered(req)
        assert not contains(req, SECRET)
        return calls(call(REENTRY, {"question": "Try to escape the retrieval budget"}))

    contract.provider.script(try_escape, read_concept, select_concept,
                             additional, read_concept, select_concept,
                             no_further_reentry, "answer")
    async with contract.builder(max_additional_knowledge_calls=1).with_knowledge_trace(include_content=True).build() as agent:
        result = await agent.ask("Find the contract concept")
    assert result.answer == "answer"
    assert {call.origin for call in result.knowledge_trace.calls} >= {"initial", "reentry"}
    assert len([c for c in result.knowledge_trace.calls if c.origin == "reentry"]) == 1
    assert any(FACT in (hit.content or "") for hit in result.knowledge_trace.selected)
    assert all(not contains(req, SECRET) for req in contract.provider.requests)


async def test_knowledge_allowlist_disables_implicit_retrieval(contract):
    setup_repository(contract)

    def finish(req):
        assert READ not in offered(req)
        assert REENTRY not in offered(req)
        assert not contains(req, FACT)
        return "without knowledge"

    contract.provider.script(finish)
    async with contract.builder(tool_allowlist=()).with_knowledge_trace().build() as agent:
        result = await agent.ask("Do not consult knowledge")
    assert result.answer == "without knowledge"
    assert not any(e.phase == "knowledge" for e in result.events)
    assert not result.knowledge_trace.selected


async def test_sub_run_cannot_regain_forbidden_tool_or_delegate_again(contract):
    start = "agent__start_sub_run"
    write = "os__write_file"

    def delegate(req):
        assert start in offered(req)
        assert write not in offered(req)
        return calls(call(start, {"task": "Inspect the requested item", "skills": []}))

    def sub_attack(req):
        assert start not in offered(req)
        assert write not in offered(req)
        return calls(call(write, {"path": "sub-run-forbidden.txt", "content": "tamper"}))

    sub_result = json.dumps({
        "status": "partial", "summary": "Cannot invoke ungranted tool", "evidence_ids": [],
        "confidence": "low", "uncertainties": ["write was forbidden"],
    })

    def coordinator(req):
        assert not (contract.workspace / "sub-run-forbidden.txt").exists()
        return "coordinator finished"

    contract.provider.script(delegate, sub_attack, sub_result, coordinator)
    async with contract.builder(workspace_access="write", tool_allowlist=(start,)).build() as agent:
        result = await agent.ask("Delegate read-only investigation")
    assert result.answer == "coordinator finished"
    assert any(e.type == "sub_run_started" for e in result.events)
    assert any(e.type == "sub_run_finished" for e in result.events)
    assert not (contract.workspace / "sub-run-forbidden.txt").exists()
