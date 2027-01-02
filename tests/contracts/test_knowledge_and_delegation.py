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
    contract.project(extra=f'''[knowledge]
mcp_servers = ["okf"]
[[mcp_servers]]
name = "okf"
builtin = "okf"
[mcp_servers.config]
repository = {json.dumps(str(directory))}
''')


def message_text(request):
    return "\n".join(str(m.get("content") or "") for m in request["messages"] if m.get("role") != "system")


def select_concept(req):
    # The wire protocol exposes host-issued reference tokens. Extract the
    # actual one received from the real read; never invent a candidate.
    assert contains(req, FACT)
    assert not contains(req, SECRET)
    token = re.search(r"\bK1\b", message_text(req))
    assert token
    return calls(call("final_result", {"source_refs": [token.group()], "coverage": "complete"}))


def read_concept(req):
    assert READ in offered(req)
    assert not contains(req, SECRET)
    return calls(call(READ, {"path": "concept.md"}))


async def test_okf_selection_is_grounded_and_reentry_respects_shared_budget(contract):
    setup_repository(contract)

    def try_escape(req):
        assert READ in offered(req)
        return calls(call(READ, {"path": "../outside.md"}))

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

    sub_result = calls(call("final_result", {
        "status": "partial", "summary": "Cannot invoke ungranted tool", "evidence_ids": [],
        "confidence": "low", "uncertainties": ["write was forbidden"],
    }))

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


async def test_cancelled_child_is_isolated_and_sdk_serializes_same_owner(contract, monkeypatch):
    """The real child graph may borrow the owner only while its SDK worker runs it."""
    import asyncio
    import threading
    from dataclasses import replace
    import pytest
    from cli_agent.native.runtime import ProductPhase
    from .harness import serve_provider
    from .test_external_mcp import configure_probe

    alpha, beta = "ALPHA-SKILL-MARKER", "BETA-SKILL-MARKER"
    parent_finding, child_finding, other_finding = "PARENT-FINDING", "CHILD-PRIVATE-FINDING", "OTHER-FINDING"
    tool_name = "probe__metadata_only"
    entered, release = threading.Event(), threading.Event()
    owners = {}
    original_request = ProductPhase.request

    async def observe(self, tools, **kwargs):
        owners[self.agent.workspace_directory] = self.agent
        return await original_request(self, tools, **kwargs)

    monkeypatch.setattr(ProductPhase, "request", observe)

    def setup(env, skill, marker):
        configure_probe(env)
        root = env.root / "skills"
        folder = root / skill
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: Synthetic test skill\n---\n{marker}\n",
            encoding="utf-8",
        )
        with env.config.open("a", encoding="utf-8") as file:
            file.write(f'\n[skills]\nenabled = true\npaths = {json.dumps([str(root)])}\n')

    setup(contract, "alpha", alpha)

    def activate(name):
        return calls(call("agent__activate_skill", {"name": name}))

    def evidence(req, identifier, statement):
        sources = re.findall(r"Quelle (C[1-9][0-9]*): user_message", message_text(req))
        assert sources
        return calls(call("agent__add_evidence", {
            "id": identifier, "type": "observation", "statement": statement, "source_refs": [sources[-1]],
        }))

    def parent_evidence(req):
        assert contains(req, alpha)
        return evidence(req, "parent", parent_finding)

    def delegate(req):
        assert contains(req, parent_finding)
        return calls(call("agent__start_sub_run", {"task": "Investigate the synthetic delegated question",
                                                   "skills": ["alpha"], "evidence_ids": []}))

    def child_write_evidence(req):
        assert contains(req, alpha)
        assert not contains(req, parent_finding)
        # Child context explicitly contains the real original user source.
        task = next(json.loads(m["content"]) for m in req["messages"]
                    if m["role"] == "user" and isinstance(m.get("content"), str)
                    and '"user_message_sources"' in m["content"])
        ref = task["user_message_sources"][0]["source_ref"]
        return calls(call("agent__add_evidence", {
            "id": "child", "type": "observation", "statement": child_finding, "source_refs": [ref],
        }))

    def pause_child(req):
        assert contains(req, child_finding)
        entered.set()
        assert release.wait(20), "test must release the provider"
        return calls(call("final_result", {"status": "partial", "summary": "cancelled child", "evidence_ids": [], "confidence": "low", "uncertainties": []}))

    def after_cancel(req):
        assert contains(req, alpha)
        assert not contains(req, child_finding)
        assert not contains(req, beta)
        return "parent recovered"

    async def approve(*args):
        return True

    contract.provider.script(activate("alpha"), calls(call(tool_name, {})),
                             parent_evidence, delegate, child_write_evidence, pause_child, after_cancel)
    other_root = contract.root / "other"
    other_root.mkdir()
    other_workspace = other_root / "workspace"
    other_workspace.mkdir()
    with serve_provider() as other_provider:
        other = replace(contract, root=other_root, workspace=other_workspace,
                        config=other_root / "config.toml", admin=other_root / "admin.toml", provider=other_provider)
        setup(other, "beta", beta)

        def other_evidence(req):
            assert contains(req, beta)
            assert not contains(req, alpha)
            assert not contains(req, parent_finding)
            assert not contains(req, child_finding)
            return evidence(req, "other", other_finding)

        async with (
            contract.builder(workspace_access="read").with_approval_callback(approve).build() as first,
            other.builder(workspace_access="read").with_approval_callback(approve).build() as second,
        ):
            active = asyncio.create_task(first.ask("Original synthetic parent premise"))
            queued = None
            try:
                assert await asyncio.to_thread(entered.wait, 15), "child never reached provider barrier"
                owner = owners[contract.workspace]
                parent = owner._coordinator_evidence_state
                local = owner._evidence_state
                assert parent is not local
                assert "parent" in parent.evidences and "child" in local.evidences
                assert "child" not in parent.evidences
                parent_artifacts = {source["workspace_path"] for source in parent.tool_results.values()
                                    if "workspace_path" in source}
                assert parent_artifacts
                assert not owner._sub_run_artifact_refs

                # Public same-owner operations must wait behind the child.
                queued = asyncio.create_task(first.get_state())
                await asyncio.sleep(0)
                assert not queued.done()
                count = len(contract.provider.requests)

                def other_complete(req):
                    assert contains(req, other_finding)
                    assert not any(contains(req, path) for path in parent_artifacts)
                    assert not contains(req, child_finding)
                    return "other complete"

                other_provider.script(activate("beta"), calls(call(tool_name, {})), other_evidence, other_complete)
                assert (await asyncio.wait_for(second.ask("Separate owner premise"), 15)).answer == "other complete"
                assert not queued.done()
                assert len(contract.provider.requests) == count
                other_owner = owners[other.workspace]
                assert other_owner._evidence_state is not local and other_owner._evidence_state is not parent
                assert "other" in other_owner._evidence_state.evidences
                other_artifacts = {source["workspace_path"] for source in other_owner._evidence_state.tool_results.values()
                                   if "workspace_path" in source}
                assert other_artifacts and parent_artifacts.isdisjoint(other_artifacts)
                assert set(other_owner._skills.active) == {"beta"}

                active.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await active
                release.set()
                await asyncio.wait_for(queued, 10)
                assert owner._evidence_state is parent
                assert "child" not in parent.evidences
                assert set(owner._skills.active) == {"alpha"}
                assert getattr(owner, "_sub_run_artifact_refs", None) is None
                assert (await first.ask("New parent request")).answer == "parent recovered"
            finally:
                release.set()
                if not active.done():
                    active.cancel()
                    await asyncio.gather(active, return_exceptions=True)
                if queued is not None and not queued.done():
                    queued.cancel()
                    await asyncio.gather(queued, return_exceptions=True)
        other_provider.assert_complete()


async def test_role_configured_coordinator_delegates_worker_only_mcp(contract):
    """The live product route and actual model wire catalog enforce both roles."""
    read = "os__read_file"
    start = "agent__start_sub_run"
    folder = contract.workspace / ".cli-agent"
    folder.mkdir()
    for name, text in (("common.md", "COMMON-PLANNING-ROLE"),
                       ("main.md", "MAIN-COORDINATOR-ROLE"),
                       ("worker.md", "WORKER-ANALYST-ROLE")):
        (folder / name).write_text(text, encoding="utf-8")
    (contract.workspace / "input.txt").write_text("WORKER-ONLY-CONTENT", encoding="utf-8")
    contract.project(agent_options='system_prompt = "common.md"\nplanning_enabled = true',
                     extra='''[agent.main]
system_prompt = "main.md"
exclude_mcp = ["os"]
[agent.sub_run]
system_prompt = "worker.md"
tool_description = "WORKER-READ-CAPABILITY"
''')

    def planner(req):
        assert contains(req, "COMMON-PLANNING-ROLE")
        assert not contains(req, "MAIN-COORDINATOR-ROLE")
        assert not contains(req, "WORKER-ANALYST-ROLE")
        assert not contains(req, read)
        assert not contains(req, start)
        assert not contains(req, "WORKER-READ-CAPABILITY")
        assert not contains(req, "Informational Main tool catalog")
        assert not contains(req, "Available through a delegated sub-run only")
        assert offered(req) == {"final_result"}
        return calls(call("final_result", {"plan": None}))

    def main(req):
        assert contains(req, "MAIN-COORDINATOR-ROLE")
        assert not contains(req, "COMMON-PLANNING-ROLE")
        assert not contains(req, "WORKER-ANALYST-ROLE")
        assert not contains(req, "Available through a delegated sub-run only")
        assert read not in offered(req)
        assert start in offered(req)
        definition = next(t["function"] for t in req["tools"] if t["function"]["name"] == start)
        assert "WORKER-READ-CAPABILITY" in definition["description"]
        assert "evidence_ids" in definition["parameters"]["properties"]
        return calls(call(read, {"path": "input.txt"}))

    def delegate(req):
        assert not contains(req, "WORKER-ONLY-CONTENT")
        assert read not in offered(req)
        return calls(call(start, {"task": "Read the content of input.txt once", "skills": []}))

    def worker(req):
        assert contains(req, "WORKER-ANALYST-ROLE")
        assert not contains(req, "MAIN-COORDINATOR-ROLE")
        assert not contains(req, "COMMON-PLANNING-ROLE")
        assert read in offered(req)
        assert start not in offered(req)
        return calls(call(read, {"path": "input.txt"}))

    def worker_result(req):
        assert contains(req, "WORKER-ONLY-CONTENT")
        return calls(call("final_result", {
            "status": "partial", "summary": "Read the requested source", "evidence_ids": [],
            "confidence": "high", "uncertainties": [],
        }))

    def finish(req):
        assert read not in offered(req)
        assert contains(req, "MAIN-COORDINATOR-ROLE")
        assert not contains(req, "WORKER-ANALYST-ROLE")
        return "Finished"

    contract.provider.script(planner, main, delegate, worker, worker_result, finish)
    async with contract.builder(workspace_access="read").build() as agent:
        result = await agent.ask("Read the requested file through the delegated worker")
    assert result.answer == "Finished"


async def test_worker_mcp_exclusion_cannot_be_bypassed(contract):
    read = "os__read_file"
    start = "agent__start_sub_run"
    (contract.workspace / "input.txt").write_text("DO-NOT-READ-IN-CHILD", encoding="utf-8")
    contract.project(extra='[agent.sub_run]\nexclude_mcp = ["os"]\n')

    def main(req):
        assert read in offered(req)
        return calls(call(start, {"task": "Try to read the requested source", "skills": []}))

    def worker(req):
        assert read not in offered(req)
        return calls(call(read, {"path": "input.txt"}))

    def child_result(req):
        assert not contains(req, "DO-NOT-READ-IN-CHILD")
        return calls(call("final_result", {
            "status": "blocked", "summary": "The source tool was excluded", "evidence_ids": [],
            "confidence": "low", "uncertainties": [],
        }))

    def finish(req):
        assert read in offered(req)
        assert not contains(req, "DO-NOT-READ-IN-CHILD")
        return "Finished"

    contract.provider.script(main, worker, child_result, finish)
    async with contract.builder(workspace_access="read").build() as agent:
        result = await agent.ask("Check the role boundary")
    assert result.answer == "Finished"
