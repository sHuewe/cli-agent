from __future__ import annotations

import json
from types import SimpleNamespace
from dataclasses import replace

import pytest

from cli_agent.platform.artifact_publication import PUBLISH_TOOL_NAME, register_artifact
from cli_agent.runtime.agent import CliAgent
from cli_agent.runtime.sandbox_tools import (
    EXECUTE_CODE, EXECUTE_SKILL_SCRIPT, SandboxInputError, SandboxTools, snapshot_skill,
)
from cli_agent.runtime.skills import ACTIVATE_SKILL
from cli_agent.sandbox.runtime import ExecutionResult, SandboxError
from cli_agent.security.mcp_result_artifacts import ArtifactError, McpResultArtifacts
from cli_agent.settings.config import SkillsConfig
from cli_agent.settings.sandbox_config import RuntimeConfig, SandboxConfig
from cli_agent.settings.skill_bindings import script_tool_name

PDF_SCRIPT = script_tool_name("pdf")


async def approve_network_tool(name, arguments):
    return True

RUNTIME = RuntimeConfig("python", "sha256:" + "a" * 64)
POLICY = SandboxConfig(True, (RUNTIME,), (("pdf", "python"),), "python")


def fixture_skill(tmp_path):
    root = tmp_path / "skills"
    skill = root / "pdf"
    (skill / "scripts").mkdir(parents=True)
    (skill / "assets").mkdir()
    (skill / "SKILL.md").write_text("---\nname: pdf\ndescription: Process PDFs.\n---\nUse scripts/run.py.", encoding="utf-8")
    (skill / "scripts" / "run.py").write_text("print('done')", encoding="utf-8")
    (skill / "assets" / "template.bin").write_bytes(b"\xff\x00")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return root, skill, workspace


class FakeRuntime:
    def __init__(self):
        self.calls = []

    async def execute(self, runtime, argv, files):
        self.calls.append((runtime, argv, dict(files)))
        return ExecutionResult(0, "done", "", {"report.pdf": b"\x00\xff"})


class Model:
    model = "test"
    base_url = "test://model"

    def __init__(self):
        self.seen = []

    async def chat(self, messages, tools, **kwargs):
        self.seen.append((messages, tools))
        return {"role": "assistant", "content": "Done"}


def tool_names(tools):
    return {tool["function"]["name"] for tool in tools}


def test_memory_artifacts_are_session_owned_and_publishable(tmp_path):
    first = McpResultArtifacts(tmp_path, ())
    second = McpResultArtifacts(tmp_path, ())
    ref = first.save_binary_batch({"test.bin": b"\xff\x00"})["test.bin"]
    assert first.read_registered(ref) == b"\xff\x00"
    assert not (tmp_path / ".cli-agent").exists()
    _, published = register_artifact(first, ref, "test.bin")
    assert published.path == ref
    with pytest.raises(ArtifactError):
        second.read_registered(ref)
    first.cleanup()
    with pytest.raises(ArtifactError):
        first.read_registered(ref)


@pytest.mark.asyncio
async def test_skill_activation_authorization_and_artifact_chaining(tmp_path):
    root, _, workspace = fixture_skill(tmp_path)
    agent = CliAgent(workspace, Model(), (), skills=SkillsConfig(True, (root,)), sandbox_policy=POLICY)
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    assert PDF_SCRIPT not in tool_names(agent._skill_tools())
    assert EXECUTE_CODE in tool_names(agent._skill_tools())
    with pytest.raises(SandboxError):
        await agent._sandbox_tools.call(agent, PDF_SCRIPT,
            {"script": "scripts/run.py", "args": []})
    agent._skills.activate("pdf")
    assert PDF_SCRIPT in tool_names(agent._skill_tools())
    assert "Use the authorized sandbox tool" in agent._skill_prompt_section()
    result = json.loads(await agent._sandbox_tools.call(agent, PDF_SCRIPT,
        {"script": "scripts/run.py", "args": ["--input", "/work/input/data.json"],
         "inputs": [{"name": "data.json", "text": "{}"}]}))
    runtime, argv, files = fake.calls[-1]
    assert runtime == RUNTIME
    assert argv == [RUNTIME.interpreter, "-B", "-u", "/work/skill/scripts/run.py", "--input", "/work/input/data.json"]
    assert files["skill/assets/template.bin"] == b"\xff\x00"
    assert files["input/data.json"] == b"{}"
    ref = result["artifacts"][0]["artifact"]
    assert agent._result_artifacts.read_registered(ref) == b"\x00\xff"
    await agent._sandbox_tools.call(agent, EXECUTE_CODE,
        {"code": "print(1)", "language": "python", "inputs": [{"name": "report.pdf", "artifact": ref}]})
    assert fake.calls[-1][2]["input/report.pdf"] == b"\x00\xff"
    assert not (workspace / ".cli-agent").exists()
    await agent.close()


@pytest.mark.asyncio
async def test_network_grant_is_only_for_selected_active_skill(tmp_path):
    root, _, workspace = fixture_skill(tmp_path)
    other = root / "docx"
    (other / "scripts").mkdir(parents=True)
    (other / "SKILL.md").write_text("---\nname: docx\ndescription: Process documents.\n---\nUse scripts/run.py.", encoding="utf-8")
    (other / "scripts" / "run.py").write_text("print('done')", encoding="utf-8")
    policy = replace(POLICY, skills=(("pdf", "python"), ("docx", "python")),
                     network_enabled_skills=("pdf",))
    agent = CliAgent(workspace, Model(), (), skills=SkillsConfig(True, (root,)), sandbox_policy=policy,
                     approval_callback=approve_network_tool)
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    with pytest.raises(SandboxError):
        await agent._sandbox_tools.call(agent, EXECUTE_CODE,
            {"skill": "pdf", "language": "python", "code": "print(1)"})
    agent._skills.activate("pdf")
    agent._skills.activate("docx")
    for skill in ("pdf", "docx"):
        await agent._sandbox_tools.call(agent, script_tool_name(skill),
            {"script": "scripts/run.py", "args": []})
        assert fake.calls[-1][0].network_enabled is (skill == "pdf")
        if skill == "pdf":
            with pytest.raises(SandboxError, match="network-enabled"):
                await agent._sandbox_tools.call(agent, EXECUTE_CODE,
                    {"skill": skill, "language": "python", "code": "print(1)"})
        else:
            await agent._sandbox_tools.call(agent, EXECUTE_CODE,
                {"skill": skill, "language": "python", "code": "print(1)"})
            assert not fake.calls[-1][0].network_enabled
    await agent._sandbox_tools.call(agent, EXECUTE_CODE,
        {"language": "python", "code": "print(1)"})
    assert fake.calls[-1][0].network_enabled is False
    with pytest.raises(SandboxError):
        await agent._sandbox_tools.call(agent, EXECUTE_CODE,
            {"skill": "docx", "language": "python", "code": "print(1)", "network_enabled": True})
    assert len(fake.calls) == 4
    await agent.close()


@pytest.mark.asyncio
async def test_mcp_metadata_artifact_can_be_consumed_without_model_roundtrip(tmp_path):
    agent = CliAgent(tmp_path, Model(), (), sandbox_policy=POLICY)
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    ref = agent._result_artifacts.save("large dataset", structured=False)
    await agent._sandbox_tools.call(agent, EXECUTE_CODE, {
        "code": "print(1)", "language": "python", "inputs": [{"name": "dataset.txt", "artifact": ref}],
    })
    assert fake.calls[-1][2]["input/dataset.txt"] == b"large dataset"
    await agent.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"code": "print(1)", "language": "python", "runtime": "other"},
    {"code": "print(1)", "language": "python", "inputs": [{"name": "../x", "text": "x"}]},
    {"code": "print(1)", "language": "python", "inputs": [{"name": "x", "text": "x", "artifact": "bad"}]},
    {"code": "print(1)", "language": "python", "inputs": [{"name": "x", "workspace_path": "private.txt"}]},
    {"code": "print(1)", "language": "python", "inputs": [{"name": "x", "text": "x"}, {"name": "x", "text": "y"}]},
])
async def test_input_validation_precedes_execution(tmp_path, arguments):
    agent = CliAgent(tmp_path, Model(), (), sandbox_policy=POLICY)
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    with pytest.raises(SandboxError):
        await agent._sandbox_tools.call(agent, EXECUTE_CODE, arguments)
    assert not fake.calls


@pytest.mark.asyncio
async def test_workspace_import_checks_os_permissions_and_exclusions(tmp_path):
    from cli_agent.settings.config import McpServerConfig

    source = tmp_path / "source.bin"
    source.write_bytes(b"\x00\xff")
    protected = tmp_path / "protected.bin"
    protected.write_bytes(b"private")
    config = McpServerConfig(name="os", command="unused", built_in=True,
                             literal_args=("--protected-path", str(protected)))
    agent = CliAgent(tmp_path, Model(), (config,), workspace_access="read", sandbox_policy=POLICY)
    agent._active_servers.add("os")
    agent._server_tools["os"] = [{"function": {"name": "os__read_file"}}]
    assert SandboxTools._workspace_input(agent, "source.bin", 100) == b"\x00\xff"
    with pytest.raises((ValueError, RuntimeError)):
        SandboxTools._workspace_input(agent, "protected.bin", 100)
    agent._disabled_tools.add("os__read_file")
    with pytest.raises(SandboxError):
        SandboxTools._workspace_input(agent, "source.bin", 100)


@pytest.mark.asyncio
async def test_flow_explicit_skills_no_general_interpreter(tmp_path):
    root, _, workspace = fixture_skill(tmp_path)
    model = Model()
    agent = CliAgent(workspace, model, (), sandbox_policy=POLICY,
                     skills=SkillsConfig(True, (root,)), automatic_skills=False)
    async with agent:
        assert await agent.ask("Work") == "Done"
    assert not tool_names(model.seen[0][1])
    model = Model()
    agent = CliAgent(workspace, model, (), sandbox_policy=POLICY,
                     skills=SkillsConfig(True, (root,)), initial_skills=("pdf",),
                     automatic_skills=False, tool_allowlist=(PDF_SCRIPT,))
    async with agent:
        assert await agent.ask("Work") == "Done"
    assert tool_names(model.seen[0][1]) == {PDF_SCRIPT}


@pytest.mark.asyncio
async def test_model_loop_executes_python_and_offers_publication_without_mcp(tmp_path):
    class CallingModel(Model):
        async def chat(self, messages, tools, **kwargs):
            self.seen.append((messages, tools))
            if len(self.seen) == 1:
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "run", "type": "function", "function": {
                        "name": EXECUTE_CODE, "arguments": {"code": "print(1)", "language": "python"},
                    }},
                ]}
            return {"role": "assistant", "content": "Done"}

    model = CallingModel()
    agent = CliAgent(tmp_path, model, (), sandbox_policy=POLICY)
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    async with agent:
        assert await agent.ask("Work") == "Done"
        assert len(fake.calls) == 1
        assert {EXECUTE_CODE, PUBLISH_TOOL_NAME} <= tool_names(model.seen[0][1])
        assert any('"artifacts"' in m.get("content", "") for m in model.seen[1][0])


@pytest.mark.asyncio
async def test_script_validation_feedback_and_runtime_redaction(tmp_path):
    root, _, workspace = fixture_skill(tmp_path)

    class CallingModel(Model):
        async def chat(self, messages, tools, **kwargs):
            self.seen.append((list(messages), tools))
            requests = [
                {"script": "run.py", "args": []},
                {"script": "../private.py", "args": []},
                {"script": "scripts/missing.py", "args": []},
                {"script": "scripts/run.py", "args": [],
                 "inputs": [{"name": "a", "text": "x", "artifact": "bad"}]},
                {"script": "scripts/run.py", "args": []},
            ]
            if len(self.seen) <= len(requests):
                index = len(self.seen) - 1
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": f"run-{index}", "type": "function", "function": {
                        "name": PDF_SCRIPT, "arguments": requests[index],
                    }},
                ]}
            return {"role": "assistant", "content": "Done"}

    class BrokenRuntime(FakeRuntime):
        async def execute(self, runtime, argv, files):
            self.calls.append((runtime, argv, files))
            raise SandboxError("Private host path /private/host/secret")

    model = CallingModel()
    agent = CliAgent(workspace, model, (), skills=SkillsConfig(True, (root,)),
                     initial_skills=("pdf",), sandbox_policy=POLICY)
    fake = BrokenRuntime()
    agent._sandbox_tools.runtime = fake
    async with agent:
        assert await agent.ask("Work") == "Done"
        assert len(fake.calls) == 1
        tool = next(t for t in model.seen[0][1] if t["function"]["name"] == PDF_SCRIPT)
        assert "INCLUDING the scripts/ prefix" in tool["function"]["parameters"]["properties"]["script"]["description"]
        responses = {m["tool_call_id"]: m["content"] for m in model.seen[-1][0]
                     if m.get("role") == "tool" and "tool_call_id" in m}
        assert "include the scripts/ prefix" in responses["run-0"]
        assert "safe relative path" in responses["run-1"]
        assert "No such installed script" in responses["run-2"]
        assert "exactly one" in responses["run-3"]
        assert responses["run-4"] == "Sandbox operation failed: invalid, unauthorized, unavailable or over quota."
        assert "secret" not in responses["run-4"]


def test_skill_snapshot_rejects_symlink(tmp_path):
    _, skill, workspace = fixture_skill(tmp_path)
    secret = workspace / "secret.txt"
    secret.write_text("private", encoding="utf-8")
    try:
        (skill / "assets" / "secret.txt").symlink_to(secret)
    except OSError:
        pytest.skip("Symlinks not available")
    with pytest.raises(SandboxError):
        snapshot_skill(skill)



@pytest.mark.asyncio
async def test_skill_runtime_authorizes_generated_javascript_without_general_interpreter(tmp_path):
    root, skill, workspace = fixture_skill(tmp_path)
    (skill / "scripts" / "render.js").write_text("console.log('doc')", encoding="utf-8")
    office = RuntimeConfig("office", RUNTIME.image,
                           interpreters=(("python", "/usr/local/bin/python"), ("javascript", "/usr/bin/node")))
    policy = SandboxConfig(True, (office,), (("pdf", "office"),))
    agent = CliAgent(workspace, Model(), (), skills=SkillsConfig(True, (root,)), sandbox_policy=policy)
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    assert EXECUTE_CODE not in tool_names(agent._skill_tools())
    agent._skills.activate("pdf")
    assert EXECUTE_CODE in tool_names(agent._skill_tools())
    await agent._sandbox_tools.call(agent, EXECUTE_CODE, {
        "skill": "pdf", "language": "javascript", "code": "console.log('hello')",
    })
    config, argv, files = fake.calls[-1]
    assert config == office
    assert argv == ["/usr/bin/node", "/work/main.cjs"]
    assert files["main.cjs"] == b"console.log('hello')"
    assert files["skill/assets/template.bin"] == b"\xff\x00"
    await agent._sandbox_tools.call(agent, PDF_SCRIPT, {
        "script": "scripts/render.js", "args": [],
    })
    assert fake.calls[-1][1] == ["/usr/bin/node", "/work/skill/scripts/render.js"]
    for arguments in (
        {"language": "javascript", "code": "1"},
        {"skill": "pdf", "language": "bash", "code": "true"},
        {"skill": "other", "language": "javascript", "code": "1"},
    ):
        with pytest.raises(SandboxError):
            await agent._sandbox_tools.call(agent, EXECUTE_CODE, arguments)
    assert len(fake.calls) == 2


def tool_call(name, arguments, call_id):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}},
    ]}


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, 3])
async def test_delegated_skill_sandbox_outcome_becomes_evidence(tmp_path, exit_code):
    from cli_agent.state.sub_runs import execute_sub_run
    from cli_agent.runtime.skills import READ_SKILL_RESOURCE

    root, skill, workspace = fixture_skill(tmp_path)
    other = root / "other"
    other.mkdir()
    (other / "SKILL.md").write_text("---\nname: other\ndescription: Other skill.\n---\nOther secret guidance.", encoding="utf-8")

    class ResultRuntime(FakeRuntime):
        async def execute(self, runtime, argv, files):
            self.calls.append((runtime, argv, dict(files)))
            return ExecutionResult(exit_code, "done", "", {"report.pdf": b"\x00\xff"} if not exit_code else {})

    class ChildModel(Model):
        async def chat(self, messages, tools, **kwargs):
            self.seen.append((messages, tools))
            offered = tool_names(tools)
            assert {EXECUTE_CODE, PDF_SCRIPT, READ_SKILL_RESOURCE, "agent__add_evidence"} <= offered
            assert ACTIVATE_SKILL not in offered
            assert "agent__start_sub_run" not in offered and PUBLISH_TOOL_NAME not in offered
            assert "Use scripts/run.py." in messages[0]["content"]
            assert "Other secret guidance." not in messages[0]["content"]
            assert "Available skills (activate" not in messages[0]["content"]
            if len(self.seen) == 1:
                return tool_call(EXECUTE_CODE, {"skill": "pdf", "language": "python", "code": "print(1)"}, "run-child")
            if len(self.seen) == 2:
                result = next(json.loads(m["content"]) for m in messages if m.get("tool_call_id") == "run-child")
                assert result["exit_code"] == exit_code
                return tool_call("agent__add_evidence", {
                    "id": "document-result", "type": "observation",
                    "statement": "Verified document creation outcome: exit " + str(exit_code),
                    "source_refs": [result["source_ref"]],
                }, "save-child")
            return {"role": "assistant", "content": json.dumps({
                "status": "partial" if exit_code else "completed",
                "summary": "Document outcome verified", "evidence_ids": ["document-result"],
                "confidence": "high", "uncertainties": [],
            })}

    model = ChildModel()
    agent = CliAgent(workspace, model, (), sandbox_policy=POLICY,
                     skills=SkillsConfig(True, (root,)), initial_skills=("pdf", "other"))
    fake = ResultRuntime()
    agent._sandbox_tools.runtime = fake
    parent_manager, parent_sandbox, parent_state = agent._skills, agent._sandbox_tools, agent._evidence_state
    async with agent:
        result = await execute_sub_run(agent, {"task": "Create a document and verify its execution outcome", "skills": ["pdf"]})
        assert result["evidence_ids"] == ["document-result"]
        assert agent.sub_run_snapshots()[-1]["tools"] == model.seen[-1][1]
        assert not agent.working_tools_snapshot()  # standalone sub-run did not overwrite main diagnostics
        assert agent._skills is parent_manager and agent._sandbox_tools is parent_sandbox
        assert agent._evidence_state is parent_state and not hasattr(agent, "_sub_run_artifact_refs")
        assert set(agent._skills.active) == {"pdf", "other"}
        evidence = parent_state.evidences["document-result"]
        assert evidence["tool_calls"][0]["sandbox_exit_code"] == exit_code
        source_artifacts = parent_state.model_snapshot().get("source_artifacts", {})
        if not exit_code:
            entry = next(iter(source_artifacts.values()))["artifacts"][0]
            assert agent._result_artifacts.read_registered(entry["artifact"]) == b"\x00\xff"
            _, published = register_artifact(agent._result_artifacts, entry["artifact"], "report.pdf")
            assert published.filename == "report.pdf"
            parent_state.begin_task()
            assert not parent_state.model_snapshot().get("source_artifacts")
        else:
            assert not source_artifacts


@pytest.mark.asyncio
async def test_sub_run_tool_snapshot_tracks_latest_request_after_soft_limit(tmp_path, monkeypatch):
    from cli_agent.runtime.skills import READ_SKILL_RESOURCE
    from cli_agent.state.sub_runs import execute_sub_run

    monkeypatch.setattr("cli_agent.native.conversation_phase.SUB_RUN_SOFT_TOOL_LIMIT", 1)
    root, _, workspace = fixture_skill(tmp_path)

    class ChildModel(Model):
        async def chat(self, messages, tools, **kwargs):
            self.seen.append((messages, tools))
            # Even during the request the viewer must show the exact current
            # child catalog, not its initial catalog or the coordinator's.
            assert agent.sub_run_snapshots()[-1]["tools"] == tools
            if len(self.seen) == 1:
                assert READ_SKILL_RESOURCE in tool_names(tools)
                return tool_call(READ_SKILL_RESOURCE, {"skill": "pdf", "path": "SKILL.md"}, "read-child")
            assert tool_names(tools) == {"agent__add_evidence"}
            return {"role": "assistant", "content": json.dumps({
                "status": "partial", "summary": "Read instructions", "evidence_ids": [],
                "confidence": "high", "uncertainties": [],
            })}

    model = ChildModel()
    agent = CliAgent(workspace, model, (), skills=SkillsConfig(True, (root,)), initial_skills=("pdf",))
    async with agent:
        await execute_sub_run(agent, {"task": "Read the installed skill instructions", "skills": ["pdf"]})
        assert len(model.seen) == 2
        assert agent.sub_run_snapshots()[-1]["tools"] == model.seen[-1][1]
        assert READ_SKILL_RESOURCE in tool_names(agent.current_tools_snapshot())


@pytest.mark.asyncio
async def test_sub_run_rejects_unactivated_and_does_not_inherit_skills(tmp_path, monkeypatch):
    from cli_agent.state.sub_runs import execute_sub_run
    root, _, workspace = fixture_skill(tmp_path)
    agent = CliAgent(workspace, Model(), (), sandbox_policy=POLICY, skills=SkillsConfig(True, (root,)))
    with pytest.raises(ValueError, match="already be active"):
        await execute_sub_run(agent, {"task": "Create a document from provided input", "skills": ["pdf"]})
    agent._skills.activate("pdf")
    parent = agent._skills
    async def child_loop(child, **kwargs):
        assert not child._skills.active
        assert not child._skills.automatic_activation
        assert not set(tool_names(kwargs["tools"])) & {EXECUTE_CODE, PDF_SCRIPT, ACTIVATE_SKILL}
        return json.dumps({"status": "blocked", "summary": "No assigned skills",
                           "evidence_ids": [], "confidence": "high", "uncertainties": []})
    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    with pytest.raises(ValueError, match="skills is required"):
        await execute_sub_run(agent, {"task": "Create a document from provided input"})
    await execute_sub_run(agent, {"task": "Create a document from provided input", "skills": []})
    assert agent._skills is parent and "pdf" in parent.active


@pytest.mark.asyncio
async def test_sub_run_schema_refreshes_after_skill_activation(tmp_path):
    from cli_agent.state.sub_runs import START_SUB_RUN, SUB_RUN_TOOL
    root, _, workspace = fixture_skill(tmp_path)
    other = root / "other"
    other.mkdir()
    (other / "SKILL.md").write_text("---\nname: other\ndescription: Other skill.\n---\nOther guidance.", encoding="utf-8")

    class ActivatingModel(Model):
        async def chat(self, messages, tools, **kwargs):
            self.seen.append((list(messages), tools))
            if len(self.seen) == 1:
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "activate", "type": "function", "function": {
                        "name": ACTIVATE_SKILL, "arguments": {"name": "pdf"},
                    }},
                ]}
            return {"role": "assistant", "content": "Done"}

    def schema(tools):
        return next(t["function"]["parameters"] for t in tools
                    if t["function"]["name"] == START_SUB_RUN)

    model = ActivatingModel()
    agent = CliAgent(workspace, model, (), sandbox_policy=POLICY,
                     skills=SkillsConfig(True, (root,)))
    async with agent:
        assert await agent.ask("Work") == "Done"
        before, after = [schema(tools) for _, tools in model.seen[:2]]
        assert "skills" in before["required"] and "skills" in after["required"]
        assert before["properties"]["skills"]["maxItems"] == 0
        assert "enum" not in before["properties"]["skills"]["items"]
        assert after["properties"]["skills"]["items"]["enum"] == ["pdf"]
        assert after["properties"]["skills"]["maxItems"] == 1
        assert "enum" not in SUB_RUN_TOOL["function"]["parameters"]["properties"]["skills"]["items"]
        assert schema(agent._model_tools())["properties"]["skills"]["items"]["enum"] == ["pdf"]
        agent._skills.reset()
        assert schema(agent._model_tools())["properties"]["skills"]["maxItems"] == 0


@pytest.mark.asyncio
async def test_sub_run_artifact_scope_accepts_only_selected_evidence_and_new_outputs(tmp_path, monkeypatch):
    from cli_agent.state.sub_runs import execute_sub_run
    root, _, workspace = fixture_skill(tmp_path)
    agent = CliAgent(workspace, Model(), (), sandbox_policy=POLICY,
                     skills=SkillsConfig(True, (root,)), initial_skills=("pdf",))
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    store = agent._result_artifacts
    refs = store.save_binary_batch({"allowed.txt": b"a", "private.txt": b"b"})
    state = agent._evidence_state
    for i, (name, ref) in enumerate(refs.items(), 1):
        source = state.register_result("call-" + str(i), tool_name=EXECUTE_CODE, sandbox_exit_code=0,
            sandbox_artifacts=[{"name": name, "artifact": ref, "size": 1}])
        state.add_evidence({"id": "e-" + str(i), "type": "observation", "statement": name, "source_refs": [source]})
    async def child_loop(child, **kwargs):
        assert child._sub_run_artifact_refs == {refs["allowed.txt"]}
        with pytest.raises(SandboxError, match="not delegated"):
            await child._sandbox_tools.call(child, EXECUTE_CODE, {"skill": "pdf", "language": "python", "code": "1",
                "inputs": [{"name": "private.txt", "artifact": refs["private.txt"]}]})
        assert "call-2" not in child._evidence_state.tool_results
        result = json.loads(await child._sandbox_tools.call(child, EXECUTE_CODE, {
            "skill": "pdf", "language": "python", "code": "1",
            "inputs": [{"name": "allowed.txt", "artifact": refs["allowed.txt"]}]}))
        assert fake.calls[-1][2]["input/allowed.txt"] == b"a"
        assert result["artifacts"][0]["artifact"] in child._sub_run_artifact_refs
        return json.dumps({"status": "blocked", "summary": "Scope verified",
                           "evidence_ids": [], "confidence": "high", "uncertainties": []})
    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    await execute_sub_run(agent, {"task": "Process explicitly delegated input artifact", "skills": ["pdf"], "evidence_ids": ["e-1"]})
    assert not hasattr(agent, "_sub_run_artifact_refs")
    assert store.read_registered(refs["private.txt"]) == b"b"


def test_execution_tools_advertise_only_eligible_skills_and_languages():
    online = RuntimeConfig("online", RUNTIME.image,
                           interpreters=(("bash", "/bin/bash"),))
    offline = RuntimeConfig("office", RUNTIME.image,
                            interpreters=(("javascript", "/usr/bin/node"),))
    policy = SandboxConfig(True, (RUNTIME, online, offline),
                           (("tt", "online"), ("docx", "office")), "python",
                           network_enabled_skills=("tt",))
    sandbox = SandboxTools(policy, runtime=FakeRuntime())
    tools = {t["function"]["name"]: t["function"] for t in sandbox.tools({"tt": "", "docx": ""})}
    script = tools[script_tool_name("tt")]
    offline_script = tools[script_tool_name("docx")]
    code = tools[EXECUTE_CODE]
    assert EXECUTE_SKILL_SCRIPT not in tools
    assert "skill" not in script["parameters"]["properties"]
    assert "skill" not in script["parameters"]["required"]
    assert script["parameters"]["properties"]["language"]["enum"] == ["bash"]
    assert offline_script["parameters"]["properties"]["language"]["enum"] == ["javascript"]
    assert "approval required" in script["description"]
    assert "Offline" in offline_script["description"]
    assert code["parameters"]["properties"]["skill"]["enum"] == ["docx"]
    assert code["parameters"]["properties"]["language"]["enum"] == ["javascript", "python"]
    assert "docx: javascript" in code["description"]
    assert "General (omit skill): python" in code["description"]
    assert "tt: bash" not in code["description"]
    assert "skill" not in code["parameters"]["required"]
    general_only = next(t["function"] for t in sandbox.tools({"tt": ""})
                        if t["function"]["name"] == EXECUTE_CODE)
    assert "skill" not in general_only["parameters"]["properties"]
    assert general_only["parameters"]["properties"]["language"]["enum"] == ["python"]
    no_general = SandboxTools(replace(policy, code_interpreter=None), runtime=FakeRuntime())
    assert tool_names(no_general.tools({"tt": ""})) == {script_tool_name("tt")}
    assert tool_names(no_general.tools({})) == set()
    code_only_skill = next(t["function"] for t in no_general.tools({"docx": "", "tt": ""})
                           if t["function"]["name"] == EXECUTE_CODE)
    assert "skill" in code_only_skill["parameters"]["required"]
    assert code_only_skill["parameters"]["properties"]["skill"]["enum"] == ["docx"]
    delegated = SandboxTools(policy, allow_interpreter=False, runtime=FakeRuntime())
    assert tool_names(delegated.tools({"tt": ""})) == {script_tool_name("tt")}


@pytest.mark.asyncio
async def test_network_enabled_only_skill_rejects_generated_code(tmp_path):
    root, _, workspace = fixture_skill(tmp_path)
    policy = replace(POLICY, code_interpreter=None, network_enabled_skills=("pdf",))
    agent = CliAgent(workspace, Model(), (), skills=SkillsConfig(True, (root,)),
                     initial_skills=("pdf",), sandbox_policy=policy, approval_callback=approve_network_tool)
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    assert EXECUTE_CODE not in tool_names(agent._skill_tools())
    with pytest.raises(SandboxError):
        await agent._sandbox_tools.call(agent, EXECUTE_CODE,
            {"skill": "pdf", "language": "python", "code": "print(1)"})
    assert not fake.calls
    await agent._sandbox_tools.call(agent, PDF_SCRIPT,
        {"script": "scripts/run.py", "args": []})
    assert fake.calls[-1][0].network_enabled
    await agent.close()


@pytest.mark.asyncio
async def test_direct_context_input_is_selected_skill_scoped(tmp_path):
    root, _, workspace = fixture_skill(tmp_path)
    context = workspace / ".cli-agent" / "context"
    context.mkdir(parents=True)
    (context / "input.csv").write_text("private-source", encoding="utf-8")
    agent = CliAgent(workspace, Model(), (), sandbox_policy=POLICY,
        skills=SkillsConfig(True, (root,), context_files={"pdf": {
            "source": {"path": "input.csv", "mode": "resource"}}}), initial_skills=("pdf",))
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    assert "private-source" not in agent._skill_prompt_section()
    await agent._sandbox_tools.call(agent, PDF_SCRIPT, {
        "script": "scripts/run.py", "args": [],
        "inputs": [{"name": "source.csv", "context_file": "source"}]})
    assert fake.calls[-1][2]["input/source.csv"] == b"private-source"
    for name in ("../input.csv", "input.csv", "another-skill/source"):
        with pytest.raises(SandboxError):
            await agent._sandbox_tools.call(agent, PDF_SCRIPT, {
                "script": "scripts/run.py", "args": [],
                "inputs": [{"name": "source.csv", "context_file": name}]})
    with pytest.raises(SandboxError):
        await agent._sandbox_tools.call(agent, EXECUTE_CODE, {
            "skill": "pdf", "language": "python", "code": "1",
            "inputs": [{"name": "source.csv", "context_file": "source"}]})
    assert len(fake.calls) == 1
    await agent.close()


BOUND_RENDER = "skill__pdf__render"


def bound_config(root, *, context_files=None):
    return SkillsConfig(True, (root,), context_files=context_files or {}, tools={"pdf": {
        "render": {
            "description": "Render a registered document",
            "script": "scripts/run.py",
            "args": ["--format", "pdf"],
            "parameters": {
                "title": {"type": "string", "flag": "--title", "required": True},
                "source": {"type": "context_file", "flag": "--source", "filename": "source.csv"},
                "previous": {"type": "artifact", "flag": "--previous", "filename": "previous.pdf"},
            },
        },
    }})


@pytest.mark.asyncio
async def test_bound_tool_uses_existing_sandbox_and_scoped_inputs(tmp_path):
    root, _, workspace = fixture_skill(tmp_path)
    context = workspace / ".cli-agent" / "context"
    context.mkdir(parents=True)
    (context / "input.csv").write_text("private-source", encoding="utf-8")
    settings = bound_config(root, context_files={"pdf": {
        "source": {"path": "input.csv", "mode": "resource"}}})
    agent = CliAgent(workspace, Model(), (), skills=settings, sandbox_policy=POLICY)
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    assert BOUND_RENDER not in tool_names(agent._skill_tools())
    with pytest.raises(SandboxError):
        await agent._sandbox_tools.call(agent, BOUND_RENDER, {"title": "Doc"})
    agent._skills.activate("pdf")
    assert BOUND_RENDER in tool_names(agent._skill_tools())
    previous = agent._result_artifacts.save_binary_batch({"previous.pdf": b"old"})["previous.pdf"]
    result = json.loads(await agent._sandbox_tools.call(agent, BOUND_RENDER, {
        "title": "A B", "source": "source", "previous": previous}))
    runtime, argv, files = fake.calls[-1]
    assert runtime == RUNTIME
    assert argv == [RUNTIME.interpreter, "-B", "-u", "/work/skill/scripts/run.py",
                    "--format", "pdf", "--title", "A B",
                    "--source", "/work/input/source.csv", "--previous", "/work/input/previous.pdf"]
    assert files["input/source.csv"] == b"private-source"
    assert files["input/previous.pdf"] == b"old"
    assert result["exit_code"] == 0
    assert agent._result_artifacts.read_registered(result["artifacts"][0]["artifact"]) == b"\x00\xff"
    for arguments in ({"title": "--help"}, {"title": "Doc", "source": "../input.csv"},
                      {"title": "Doc", "script": "scripts/other.py"}):
        with pytest.raises(SandboxError):
            await agent._sandbox_tools.call(agent, BOUND_RENDER, arguments)
    assert len(fake.calls) == 1
    agent._skills.reset()
    assert BOUND_RENDER not in tool_names(agent._skill_tools())
    await agent.close()


@pytest.mark.asyncio
async def test_bound_tool_allowlist_and_dynamic_activation(tmp_path):
    root, _, workspace = fixture_skill(tmp_path)

    class CallingModel(Model):
        async def chat(self, messages, tools, **kwargs):
            self.seen.append((messages, tools))
            offered = tool_names(tools)
            assert PDF_SCRIPT not in offered
            if len(self.seen) == 1:
                assert BOUND_RENDER not in offered
                return tool_call(ACTIVATE_SKILL, {"name": "pdf"}, "activate")
            if len(self.seen) == 2:
                assert BOUND_RENDER in offered
                assert len([t for t in tools if t["function"]["name"] == BOUND_RENDER]) == 1
                return tool_call(BOUND_RENDER, {"title": "Document"}, "bound")
            if len(self.seen) == 3:
                # Stale/guessed generic or bound names must not reach the runtime.
                return tool_call(PDF_SCRIPT, {"script": "scripts/run.py",
                                                        "args": []}, "forbidden")
            return {"role": "assistant", "content": "Done"}

    model = CallingModel()
    agent = CliAgent(workspace, model, (), sandbox_policy=POLICY,
                     skills=bound_config(root), tool_allowlist=(ACTIVATE_SKILL, BOUND_RENDER))
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    async with agent:
        assert await agent.ask("Work") == "Done"
        assert len(fake.calls) == 1
        assert BOUND_RENDER in tool_names(agent._skill_tools())
        assert PDF_SCRIPT not in tool_names(agent._skill_tools())


@pytest.mark.asyncio
async def test_bound_tool_requires_authorized_runtime_and_respects_disabled_name(tmp_path):
    root, _, workspace = fixture_skill(tmp_path)
    settings = bound_config(root)
    for policy, allowlist in ((SandboxConfig(), None), (POLICY, (PDF_SCRIPT,))):
        agent = CliAgent(workspace, Model(), (), sandbox_policy=policy, skills=settings,
                         initial_skills=("pdf",), tool_allowlist=allowlist)
        fake = FakeRuntime()
        agent._sandbox_tools.runtime = fake
        assert BOUND_RENDER not in tool_names(agent._skill_tools())
        with pytest.raises(SandboxError):
            await agent._sandbox_tools.call(agent, BOUND_RENDER, {"title": "Doc"})
        assert not fake.calls
        await agent.close()


@pytest.mark.asyncio
async def test_bound_tool_evidence_and_delegated_artifact_scope(tmp_path, monkeypatch):
    from cli_agent.state.sub_runs import execute_sub_run
    root, _, workspace = fixture_skill(tmp_path)
    agent = CliAgent(workspace, Model(), (), sandbox_policy=POLICY,
                     skills=bound_config(root), initial_skills=("pdf",))
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    previous = agent._result_artifacts.save_binary_batch({"private.pdf": b"private"})["private.pdf"]

    async def child_loop(child, **kwargs):
        assert BOUND_RENDER in tool_names(child._skill_tools())
        with pytest.raises(SandboxError, match="not delegated"):
            await child._sandbox_tools.call(child, BOUND_RENDER,
                                            {"title": "Doc", "previous": previous})
        result = json.loads(await child._sandbox_tools.call(child, BOUND_RENDER, {"title": "Doc"}))
        assert result["artifacts"][0]["artifact"] in child._sub_run_artifact_refs
        return json.dumps({"status": "blocked", "summary": "Scope verified",
                           "evidence_ids": [], "confidence": "high", "uncertainties": []})

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", child_loop)
    await execute_sub_run(agent, {"task": "Verify delegated binding and artifact scope", "skills": ["pdf"]})
    assert len(fake.calls) == 1

    async def no_skill_loop(child, **kwargs):
        assert BOUND_RENDER not in tool_names(child._skill_tools())
        with pytest.raises(SandboxError):
            await child._sandbox_tools.call(child, BOUND_RENDER, {"title": "Doc"})
        return json.dumps({"status": "blocked", "summary": "Scope verified",
                           "evidence_ids": [], "confidence": "high", "uncertainties": []})

    monkeypatch.setattr("cli_agent.runtime.product_phase.run_product_phase", no_skill_loop)
    await execute_sub_run(agent, {"task": "Verify binding is unavailable without skill delegation", "skills": []})
    assert len(fake.calls) == 1
    await agent.close()


@pytest.mark.asyncio
async def test_bound_tool_real_delegated_loop_preserves_evidence_identity(tmp_path):
    from cli_agent.state.sub_runs import execute_sub_run

    class ChildModel(Model):
        async def chat(self, messages, tools, **kwargs):
            self.seen.append((messages, tools))
            assert BOUND_RENDER in tool_names(tools)
            if len(self.seen) == 1:
                return tool_call(BOUND_RENDER, {"title": "Doc"}, "bound-child")
            if len(self.seen) == 2:
                result = next(json.loads(m["content"]) for m in messages if m.get("tool_call_id") == "bound-child")
                assert result["exit_code"] == 0
                return tool_call("agent__add_evidence", {
                    "id": "bound-result", "type": "observation",
                    "statement": "Verified bound execution", "source_refs": [result["source_ref"]],
                }, "save-child")
            return {"role": "assistant", "content": json.dumps({
                "status": "completed", "summary": "Verified",
                "evidence_ids": ["bound-result"], "confidence": "high", "uncertainties": [],
            })}

    root, _, workspace = fixture_skill(tmp_path)
    agent = CliAgent(workspace, ChildModel(), (), sandbox_policy=POLICY,
                     skills=bound_config(root), initial_skills=("pdf",))
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    async with agent:
        result = await execute_sub_run(agent, {"task": "Verify bound execution", "skills": ["pdf"]})
        assert result["evidence_ids"] == ["bound-result"]
        evidence = agent._evidence_state.evidences["bound-result"]
        assert evidence["tool_calls"][0]["tool_name"] == BOUND_RENDER
        assert evidence["tool_calls"][0]["sandbox_exit_code"] == 0
        assert len(fake.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,generic,bound", [
    ("generic_only", True, False), ("both", True, True), ("bindings_only", False, True),
])
async def test_script_execution_modes_enforced_for_active_and_delegated_skills(tmp_path, mode, generic, bound):
    root, _, workspace = fixture_skill(tmp_path)
    settings = replace(bound_config(root), script_execution={"pdf": {"mode": mode}})
    agent = CliAgent(workspace, Model(), (), skills=settings, sandbox_policy=POLICY,
                     initial_skills=("pdf",))
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    offered = tool_names(agent._skill_tools())
    assert (PDF_SCRIPT in offered) is generic
    assert (BOUND_RENDER in offered) is bound
    assert EXECUTE_SKILL_SCRIPT not in offered
    prompt = agent._skill_prompt_section()
    if bound:
        assert "shortcuts to existing installed skill scripts" in prompt
        assert BOUND_RENDER in prompt
    delegated = agent._skills.delegated(("pdf",))
    child_tools = agent._sandbox_tools.tools(delegated.active, bindings=delegated.tool_bindings(),
                                            generic_skills=delegated.generic_script_skills(),
                                            code_skills=delegated.generated_code_skills())
    assert (PDF_SCRIPT in tool_names(child_tools)) is generic
    assert (BOUND_RENDER in tool_names(child_tools)) is bound
    for name, args, allowed in ((PDF_SCRIPT, {"script": "scripts/run.py", "args": []}, generic),
                                (BOUND_RENDER, {"title": "Doc"}, bound),
                                (EXECUTE_SKILL_SCRIPT, {"skill": "pdf", "script": "scripts/run.py", "args": []}, False),
                                (PDF_SCRIPT, {"skill": "other", "script": "scripts/run.py", "args": []}, False)):
        if allowed:
            await agent._sandbox_tools.call(agent, name, args)
        else:
            with pytest.raises(SandboxError):
                await agent._sandbox_tools.call(agent, name, args)
    assert len(fake.calls) == int(generic) + int(bound)
    code = next(t for t in agent._skill_tools() if t["function"]["name"] == EXECUTE_CODE)
    if mode == "bindings_only":
        assert "skill" not in code["function"]["parameters"]["properties"]
        with pytest.raises(SandboxError, match="bindings-only"):
            await agent._sandbox_tools.call(agent, EXECUTE_CODE, {
                "skill": "pdf", "code": "print(1)", "language": "python"})
        # The independent offline interpreter remains usable without the skill.
        await agent._sandbox_tools.call(agent, EXECUTE_CODE, {"code": "print(1)", "language": "python"})
        assert not any(k.startswith("skill/") for k in fake.calls[-1][2])
    else:
        assert code["function"]["parameters"]["properties"]["skill"]["enum"] == ["pdf"]
    await agent.close()


@pytest.mark.asyncio
async def test_network_approval_is_exact_tool_scoped_and_offline_needs_none(tmp_path):
    root, _, workspace = fixture_skill(tmp_path)
    other = root / "docx"
    (other / "scripts").mkdir(parents=True)
    (other / "SKILL.md").write_text("---\nname: docx\ndescription: Another skill.\n---\nUse scripts/run.py.", encoding="utf-8")
    (other / "scripts" / "run.py").write_text("print('done')", encoding="utf-8")
    policy = replace(POLICY, skills=(("pdf", "python"), ("docx", "python")),
                     network_enabled_skills=("pdf", "docx"))
    decisions = []
    async def approval(name, args):
        decisions.append((name, args))
        return "session" if name == BOUND_RENDER else False
    agent = CliAgent(workspace, Model(), (), skills=bound_config(root), sandbox_policy=policy,
                     initial_skills=("pdf", "docx"), approval_callback=approval)
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    for _ in range(2):
        await agent._sandbox_tools.call(agent, BOUND_RENDER, {"title": "Doc"})
    assert len(decisions) == 1
    assert decisions[0][0] == BOUND_RENDER
    assert decisions[0][1]["script"] == "scripts/run.py"
    assert decisions[0][1]["args"] == ["--format", "pdf", "--title", "Doc"]
    for name in (PDF_SCRIPT, script_tool_name("docx")):
        with pytest.raises(SandboxError, match="not approved"):
            await agent._sandbox_tools.call(agent, name, {"script": "scripts/run.py", "args": []})
    assert [name for name, _ in decisions] == [BOUND_RENDER, PDF_SCRIPT, script_tool_name("docx")]
    assert len(fake.calls) == 2
    assert agent._session_approved_tools == {BOUND_RENDER}
    await agent.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [None, False, True])
async def test_network_model_calls_require_approval_and_offline_does_not(tmp_path, decision):
    root, _, workspace = fixture_skill(tmp_path)
    class CallingModel(Model):
        async def chat(self, messages, tools, **kwargs):
            self.seen.append((list(messages), tools))
            if len(self.seen) == 1:
                return tool_call(PDF_SCRIPT, {"script": "scripts/run.py", "args": []}, "network-call")
            return {"role": "assistant", "content": "Done"}
    approvals = []
    async def approval(name, args):
        approvals.append(name)
        return decision
    for online in (False, True):
        approvals.clear()
        model = CallingModel()
        agent = CliAgent(workspace, model, (), skills=SkillsConfig(True, (root,)),
                         sandbox_policy=replace(POLICY, network_enabled_skills=("pdf",) if online else ()),
                         initial_skills=("pdf",), approval_callback=approval if decision is not None else None)
        fake = FakeRuntime()
        agent._sandbox_tools.runtime = fake
        async with agent:
            assert await agent.ask("Work") == "Done"
            assert len(fake.calls) == int(not online or decision is True)
            assert approvals == ([PDF_SCRIPT] if online and decision is not None else [])
            if online and decision is not True:
                assert any("not approved" in m.get("content", "") for m in model.seen[-1][0]
                           if m.get("role") == "tool")


@pytest.mark.asyncio
async def test_workspace_import_has_no_private_artifact_exception(tmp_path):
    from cli_agent.platform.os_operations import WorkspaceError
    from cli_agent.settings.config import McpServerConfig

    os_server = McpServerConfig(name="os", command="unused", built_in=True)
    agent = CliAgent(tmp_path, Model(), (os_server,), workspace_access="read", sandbox_policy=POLICY)
    agent._active_servers.add("os")
    agent._server_tools["os"] = [{"function": {"name": "os__read_file"}}]
    store = agent._result_artifacts
    ref = store.save("private data", structured=False)
    assert store.workspace.resolve_readable_file(ref, direct=True) == tmp_path.resolve() / ref
    # The workspace policy itself must deny the session path, independently
    # of the earlier sandbox-relative-path syntax validation.
    assert not store.import_workspace.allowed_paths
    with pytest.raises(WorkspaceError):
        store.import_workspace.resolve_readable_file(ref, direct=True)
    with pytest.raises(SandboxError):
        SandboxTools._workspace_input(agent, ref, 100)

    # The registered route still works, with original identity and digest.
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    await agent._sandbox_tools.call(agent, EXECUTE_CODE, {
        "code": "print(1)", "language": "python",
        "inputs": [{"name": "data.txt", "artifact": ref}],
    })
    assert fake.calls[-1][2]["input/data.txt"] == b"private data"
    await agent.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("link_type", ["hardlink", "symlink"])
async def test_workspace_import_rejects_link_alias_of_private_artifact(tmp_path, link_type):
    import os
    from cli_agent.platform.os_operations import WorkspaceError
    from cli_agent.settings.config import McpServerConfig

    os_server = McpServerConfig(name="os", command="unused", built_in=True)
    agent = CliAgent(tmp_path, Model(), (os_server,), workspace_access="read", sandbox_policy=POLICY)
    agent._active_servers.add("os")
    agent._server_tools["os"] = [{"function": {"name": "os__read_file"}}]
    store = agent._result_artifacts
    ref = store.save("private data", structured=False)
    alias = tmp_path / "alias.txt"
    try:
        try:
            if link_type == "hardlink":
                os.link(tmp_path / ref, alias)
            else:
                alias.symlink_to(tmp_path / ref)
        except OSError:
            pytest.skip(f"{link_type} not available on the test filesystem")
        with pytest.raises(WorkspaceError):
            SandboxTools._workspace_input(agent, "alias.txt", 100)
    finally:
        alias.unlink(missing_ok=True)
        await agent.close()


@pytest.mark.asyncio
async def test_tool_rejects_excessive_implicit_entries_before_executor(tmp_path, monkeypatch):
    from cli_agent.sandbox import runtime

    agent = CliAgent(tmp_path, Model(), (), sandbox_policy=POLICY)
    fake = FakeRuntime()
    agent._sandbox_tools.runtime = fake
    monkeypatch.setattr(runtime, "MAX_FILES", 4)
    with pytest.raises(SandboxError, match="entry quota"):
        await agent._sandbox_tools.call(agent, EXECUTE_CODE, {
            "code": "print(1)", "language": "python",
            "inputs": [{"name": "a/b/c/d/file", "text": ""}],
        })
    assert not fake.calls
    await agent.close()


@pytest.mark.asyncio
async def test_tool_rejects_excessive_result_entries_before_registration(tmp_path, monkeypatch):
    from cli_agent.sandbox import runtime

    class ExcessiveResult(FakeRuntime):
        async def execute(self, runtime, argv, files):
            return ExecutionResult(0, "", "", {"a/b/c/d/file": b""})

    agent = CliAgent(tmp_path, Model(), (), sandbox_policy=POLICY)
    agent._sandbox_tools.runtime = ExcessiveResult()
    monkeypatch.setattr(runtime, "MAX_FILES", 4)
    with pytest.raises(SandboxError, match="entry quota"):
        await agent._sandbox_tools.call(agent, EXECUTE_CODE, {
            "code": "print(1)", "language": "python",
        })
    assert not agent._result_artifacts._memory_files
    await agent.close()
