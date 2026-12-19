"""Actual Pydantic AI agents without the cli-agent SDK or session runtime."""
import sys

import pytest
from pydantic_ai import Agent, DeferredToolRequests
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.workspaces import (
    LocalWorkspaceBackend,
    SupportsCommands,
    SupportsFilesystem,
    WindowsWorkspaceBackend,
    WorkspaceBackend,
)

from cli_agent.native.deferred import resolve_effect_batch
from cli_agent.native.workspace import SecureFileSystem
from cli_agent.native.sandbox import OfflineInterpreter, generated_program
from cli_agent.native.skill_snapshots import SkillSnapshotWorkspace, snapshot_skills
from cli_agent.sandbox.runtime import ExecutionResult, SandboxError
from cli_agent.settings.sandbox_config import RuntimeConfig


def scripted_model(*responses):
    responses = iter(responses)

    def request(messages, info):
        response = next(responses)
        if callable(response):
            response = response(messages, info)
        return ModelResponse(parts=[response])

    return FunctionModel(request)


@pytest.mark.parametrize("decision", [True, False])
async def test_standalone_filesystem_native_approval(tmp_path, decision):
    fs = SecureFileSystem.for_directory(tmp_path, writable=True)
    assert isinstance(fs.backend, WorkspaceBackend)
    assert isinstance(fs.backend, SupportsFilesystem)
    assert not isinstance(fs.backend, SupportsCommands)
    model = scripted_model(ToolCallPart("write_file", {"path": "new.txt", "content": "hello"}, "write"),
                           TextPart("done"))
    agent = Agent(model, capabilities=[fs.capability()], output_type=[str, DeferredToolRequests])
    pending = await agent.run("Create file")
    assert isinstance(pending.output, DeferredToolRequests)
    assert [c.tool_call_id for c in pending.output.approvals] == ["write"]
    assert not (tmp_path / "new.txt").exists()
    result = await agent.run(message_history=pending.all_messages(),
                             deferred_tool_results=pending.output.build_results(approvals={"write": decision}))
    assert result.output == "done"
    assert (tmp_path / "new.txt").exists() is decision
    if decision:
        assert (tmp_path / "new.txt").read_text() == "hello"


@pytest.mark.parametrize("raw_path", ["a/../allowed.txt", "/workspace/allowed.txt", "../allowed.txt", ".env"])
async def test_standalone_native_paths_not_normalized_past_policy(tmp_path, raw_path):
    (tmp_path / "allowed.txt").write_text("outside-call")
    (tmp_path / ".env").write_text("secret")
    fs = SecureFileSystem.for_directory(tmp_path, writable=True)

    def verify(messages, _info):
        assert any(isinstance(p, ToolReturnPart) and p.outcome == "retried"
                   for m in messages for p in m.parts)
        assert not any(isinstance(p, ToolReturnPart) and any(marker in str(p.content) for marker in ("secret", "outside-call"))
                       for m in messages for p in m.parts)
        return TextPart("denied")

    model = scripted_model(ToolCallPart("read_file", {"path": raw_path}, "read"), verify)
    agent = Agent(model, capabilities=[fs.capability()])
    assert (await agent.run("Read")).output == "denied"


async def test_standalone_native_read_only_and_foreign_workspace(tmp_path):
    fs = SecureFileSystem.for_directory(tmp_path)

    def verify(_, info):
        assert {t.name for t in info.function_tools} == {"read_file", "list_directory"}
        return TextPart("read-only")

    agent = Agent(scripted_model(verify), capabilities=[fs.capability()])
    # Both host backends are unrestricted, but their process-lifetime contracts
    # are platform-specific. Construct the actual host backend before checking
    # the capability's own rejection, not an unsupported backend constructor.
    backend_type = WindowsWorkspaceBackend if sys.platform == "win32" else LocalWorkspaceBackend
    foreign_workspace = backend_type(tmp_path)
    assert isinstance(foreign_workspace, SupportsCommands)
    with pytest.raises(PermissionError, match="configured workspace"):
        await agent.run("Try override", workspace=foreign_workspace)
    assert (await agent.run("Inspect")).output == "read-only"


async def test_native_edit_only_unique_utf8_and_scope(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("before")
    other = tmp_path / "other.txt"
    other.write_text("before")
    fs = SecureFileSystem.for_directory(tmp_path, writable=True, scoped_write_files=(target,))
    assert await fs.edit_file("target.txt", "before", "after")
    assert target.read_text() == "after"
    with pytest.raises(Exception):
        await fs.edit_file("other.txt", "before", "after")
    assert other.read_text() == "before"


@pytest.mark.parametrize("bad", [
    [ToolCallPart("write_file", {}, "unexpected")],
    [ToolCallPart("delete_file", {}, "accepted")],
    [ToolCallPart("write_file", {}, "accepted"), ToolCallPart("delete_file", {}, "rejected")],
    [ToolCallPart("write_file", {}, "accepted"), ToolCallPart("write_file", {}, "accepted")],
])
async def test_deferred_batch_checks_all_calls_before_first_effect(bad):
    called = []

    async def execute(*args):
        called.append(args)

    with pytest.raises(RuntimeError, match="authorized response batch"):
        await resolve_effect_batch(DeferredToolRequests(calls=bad), accepted={"accepted": "write_file"},
                                   rejected={"rejected": "read_file"}, execute=execute)
    assert called == []


async def test_deferred_native_matching_batch():
    async def execute(*args):
        return "effect" if args == ("accepted", "write_file") else "denied"

    requests = DeferredToolRequests(calls=[ToolCallPart("write_file", {}, "accepted"),
                                           ToolCallPart("read_file", {}, "rejected")])
    result = await resolve_effect_batch(requests, accepted={"accepted": "write_file"},
                                        rejected={"rejected": "read_file"}, execute=execute)
    assert set(result.calls) == {"accepted", "rejected"}


async def test_standalone_sandbox_native_tool_no_container_selection():
    class Executor:
        async def execute(self, runtime, argv, files):
            assert runtime.network_enabled is False
            assert argv == ["/usr/local/bin/python", "-B", "-u", "/work/main.py"]
            assert files == {"main.py": b"print(1)"}
            return ExecutionResult(0, "1", "", {"report.txt": b"report"})

    runtime = RuntimeConfig("test", "sha256:" + "a" * 64)

    def verify(messages, info):
        assert {t.name for t in info.function_tools} == {"execute_code"}
        result = next(p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart))
        assert result["stdout"] == "1"
        assert result["files"] == [{"name": "report.txt", "size": 6}]
        return TextPart("done")

    agent = Agent(scripted_model(ToolCallPart("execute_code", {"language": "python", "code": "print(1)"}, "run"),
                                 verify), capabilities=[OfflineInterpreter(runtime, Executor())])
    assert (await agent.run("Run Python")).output == "done"


def test_generated_code_never_accepts_network_runtime():
    runtime = RuntimeConfig("test", "sha256:" + "a" * 64, network_enabled=True)
    with pytest.raises(SandboxError, match="offline"):
        generated_program(runtime, "python", "print(1)", [])
    with pytest.raises(ValueError, match="offline"):
        OfflineInterpreter(runtime, None)


async def test_skill_snapshots_native_catalog_and_no_host_paths():
    active = {"research": "---\nname: research\ndescription: Research guidance\n---\nUse sources."}
    capability = snapshot_skills(active)
    active["research"] = "modified"
    catalog = await capability.load()
    assert [s.name for s in catalog.skills] == ["research"]
    assert "Use sources." in catalog.skills[0].render()
    with pytest.raises(ValueError, match="Invalid"):
        SkillSnapshotWorkspace({"../private": "bad"})


async def test_standalone_mcp_exact_names_and_native_approval(tmp_path):
    import sys
    from pathlib import Path
    from fastmcp.client.transports import StdioTransport
    from pydantic_ai.mcp import MCPToolset
    from cli_agent.native.mcp import BoundedMCPClient, approved_mcp_tools

    # Use the product's actual SDK MCP peer without an extra server dependency.
    journal = tmp_path / "journal.txt"
    peer = Path(__file__).parent / "contracts" / "mcp_probe.py"
    transport = StdioTransport(command=sys.executable, args=[str(peer), str(journal)], keep_alive=False)
    toolset = MCPToolset(BoundedMCPClient(transport), include_instructions=False, prefer_tasks=False)

    def request(_, info):
        assert {t.name for t in info.function_tools} == {"record"}
        return ToolCallPart("record", {"value": "approved"}, "mcp")

    agent = Agent(scripted_model(request, TextPart("done")),
                  toolsets=[approved_mcp_tools(toolset, allowed=frozenset({"record"}))],
                  output_type=[str, DeferredToolRequests])
    async with toolset:
        pending = await agent.run("Call tool")
        assert [c.tool_call_id for c in pending.output.approvals] == ["mcp"]
        assert journal.read_text().splitlines() == ["started"]
        result = await agent.run(message_history=pending.all_messages(),
                                 deferred_tool_results=pending.output.build_results(approvals={"mcp": True}))
        assert result.output == "done"
        assert journal.read_text().splitlines() == ["started", "approved"]


async def test_raw_native_mcp_requires_discovery():
    from types import SimpleNamespace
    from cli_agent.native.mcp import NativeMCPSession

    calls = []

    async def list_tools():
        return [SimpleNamespace(name="ok")]

    async def call_tool(name, arguments):
        calls.append(name)
        return {"structuredContent": {"value": 1}, "_meta": {"trusted": "raw"}}

    session = NativeMCPSession(SimpleNamespace(
        list_tools=list_tools, client=SimpleNamespace(session=SimpleNamespace(call_tool=call_tool))))
    with pytest.raises(PermissionError):
        await session.call_tool("ok", {})
    await session.list_tools()
    with pytest.raises(PermissionError):
        await session.call_tool("bad", {})
    assert (await session.call_tool("ok", {}))["_meta"] == {"trusted": "raw"}
    assert calls == ["ok"]


async def test_native_read_refuses_link_swapped_between_policy_and_open(tmp_path, monkeypatch):
    from cli_agent.native import workspace as native_workspace

    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "target.txt"
    target.write_text("public")
    outside = tmp_path / "outside.txt"
    outside.write_text("private")
    try:
        link = root / "link.txt"
        link.symlink_to(outside)
    except OSError:
        pytest.skip("Symlink creation unavailable")
    real_read = native_workspace.read_bounded_regular_file

    def swap(*args, **kwargs):
        target.unlink()
        link.rename(target)
        return real_read(*args, **kwargs)

    fs = SecureFileSystem.for_directory(root)
    monkeypatch.setattr(native_workspace, "read_bounded_regular_file", swap)
    with pytest.raises((OSError, PermissionError, ValueError)):
        await fs.backend.read_bytes("/workspace/target.txt")
    assert outside.read_text() == "private"


async def test_snapshot_skills_registered_with_native_agent():
    active = {"research": "---\nname: research\ndescription: Research guidance\n---\nUse sources."}

    def verify(messages, info):
        assert "research" in str(messages) or "research" in str(info.instructions)
        assert "read_skill_file" not in {t.name for t in info.function_tools}
        return TextPart("done")

    agent = Agent(scripted_model(verify), capabilities=[snapshot_skills(active)])
    assert (await agent.run("Research")).output == "done"


async def test_external_batch_rejects_native_approval_kind():
    async def execute(*_args):
        pytest.fail("No effect may run")

    with pytest.raises(RuntimeError, match="approval kind"):
        await resolve_effect_batch(
            DeferredToolRequests(calls=[ToolCallPart("read_file", {}, "read")],
                                 approvals=[ToolCallPart("write_file", {}, "write")]),
            accepted={"read": "read_file"}, rejected={}, execute=execute,
        )


@pytest.mark.parametrize("override_path", ["a/../allowed.txt", "/workspace/allowed.txt", "forbidden.txt"])
async def test_native_approval_override_never_bypasses_effect_scope(tmp_path, override_path):
    from pydantic_ai.tools import ToolApproved

    allowed = tmp_path / "allowed.txt"
    allowed.write_text("unchanged")
    forbidden = tmp_path / "forbidden.txt"
    forbidden.write_text("protected")
    fs = SecureFileSystem.for_directory(tmp_path, writable=True, scoped_write_files=(allowed,))
    agent = Agent(scripted_model(ToolCallPart("write_file", {"path": "allowed.txt", "content": "new"}, "write"),
                                 TextPart("denied")), capabilities=[fs.capability()],
                  output_type=[str, DeferredToolRequests])
    pending = await agent.run("Write file")
    assert pending.output.approvals
    result = await agent.run(
        message_history=pending.all_messages(),
        deferred_tool_results=pending.output.build_results(approvals={
            "write": ToolApproved(override_args={"path": override_path, "content": "new"})
        }),
    )
    assert result.output == "denied"
    assert allowed.read_text() == "unchanged"
    assert forbidden.read_text() == "protected"
