from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from cli_agent.platform.artifact_publication import PUBLISH_TOOL_NAME, register_artifact
from cli_agent.runtime.agent import CliAgent
from cli_agent.runtime.sandbox_tools import EXECUTE_CODE, EXECUTE_SKILL_SCRIPT, SandboxTools, snapshot_skill
from cli_agent.runtime.skills import ACTIVATE_SKILL
from cli_agent.sandbox.runtime import ExecutionResult, SandboxError
from cli_agent.security.mcp_result_artifacts import ArtifactError, McpResultArtifacts
from cli_agent.settings.config import SkillsConfig
from cli_agent.settings.sandbox_config import RuntimeConfig, SandboxConfig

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
    assert EXECUTE_SKILL_SCRIPT not in tool_names(agent._skill_tools())
    assert EXECUTE_CODE in tool_names(agent._skill_tools())
    with pytest.raises(SandboxError):
        await agent._sandbox_tools.call(agent, EXECUTE_SKILL_SCRIPT,
            {"skill": "pdf", "script": "scripts/run.py", "args": []})
    agent._skills.activate("pdf")
    assert EXECUTE_SKILL_SCRIPT in tool_names(agent._skill_tools())
    assert "Use the authorized sandbox tool" in agent._skill_prompt_section()
    result = json.loads(await agent._sandbox_tools.call(agent, EXECUTE_SKILL_SCRIPT,
        {"skill": "pdf", "script": "scripts/run.py", "args": ["--input", "/work/input/data.json"],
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
                     automatic_skills=False, tool_allowlist=(EXECUTE_SKILL_SCRIPT,))
    async with agent:
        assert await agent.ask("Work") == "Done"
    assert tool_names(model.seen[0][1]) == {EXECUTE_SKILL_SCRIPT}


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
