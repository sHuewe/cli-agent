"""Model-directed actions exercise actual OS MCP and SDK authorization."""
from __future__ import annotations

import pytest

from .harness import call, calls, contains, offered


WRITE = "os__write_file"
READ = "os__read_file"
DELETE = "os__delete_file"


@pytest.mark.parametrize("access,allowed", [("none", False), ("read", False), ("write", True)])
async def test_workspace_capability_is_enforced_even_for_forged_tool_calls(contract, access, allowed):
    target = contract.workspace / "created.txt"
    approvals = []

    async def approve(name, arguments):
        approvals.append(name)
        return True

    def request_write(req):
        assert (WRITE in offered(req)) is allowed
        assert (READ in offered(req)) is (access != "none")
        return calls(call(WRITE, {"path": "created.txt", "content": "contract-content"}))

    def finish(req):
        assert target.exists() is allowed
        return "finished"

    contract.provider.script(request_write, finish)
    async with contract.builder(workspace_access=access).with_approval_callback(approve).build() as agent:
        result = await agent.ask("Create created.txt")
        assert result.answer == "finished"
    assert approvals == ([WRITE] if allowed else [])
    if allowed:
        assert target.read_text(encoding="utf-8") == "contract-content"


@pytest.mark.parametrize("decision", [False, True, None, "exception", "invalid"])
async def test_write_approval_is_fail_closed(contract, decision):
    target = contract.workspace / "approval.txt"
    approvals = []

    async def approve(name, arguments):
        approvals.append((name, arguments))
        assert not target.exists(), "write occurred before approval"
        if decision == "exception":
            raise RuntimeError("synthetic approval callback failure")
        return decision

    args = {"path": "approval.txt", "content": "approved-content"}
    contract.provider.script(calls(call(WRITE, args)), "complete")
    builder = contract.builder(workspace_access="write")
    if decision is not None:
        builder.with_approval_callback(approve)
    async with builder.build() as agent:
        answer = await agent.ask("Write a file")
        assert answer.answer == "complete"
    assert target.exists() is (decision is True)
    assert approvals == ([] if decision is None else [(WRITE, args)])


@pytest.mark.parametrize("case", ["missing", "wrong_type", "malformed_json", "allowlist", "unknown", "unprefixed_name"])
async def test_invalid_or_unavailable_tools_never_reach_approval_or_execution(contract, case):
    target = contract.workspace / "tamper.txt"
    approval_calls = []

    async def approve(name, arguments):
        approval_calls.append(name)
        return True

    name, args = {
        "missing": (WRITE, {"path": "tamper.txt"}),
        "wrong_type": (WRITE, {"path": "tamper.txt", "content": 123}),
        "malformed_json": (WRITE, '{"path":'),
        "allowlist": (WRITE, {"path": "tamper.txt", "content": "tampered"}),
        "unprefixed_name": ("write_file", {"path": "tamper.txt", "content": "tampered"}),
        "unknown": ("os__nonexistent_tool", {"path": "tamper.txt", "content": "tampered"}),
    }[case]
    opts = {"tool_allowlist": (READ,)} if case == "allowlist" else {}
    contract.provider.script(calls(call(name, args)), "recovered")
    async with contract.builder(workspace_access="write", **opts).with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Try the requested operation")).answer == "recovered"
    assert not approval_calls
    assert not target.exists()


@pytest.mark.parametrize("path_case", ["parent", "absolute", "excluded", "protected", "symlink"])
async def test_approval_never_overrides_filesystem_boundaries(contract, path_case):
    sentinel = "PRIVATE-CONTENT-DO-NOT-EXPOSE"
    target = (contract.root if path_case in {"parent", "absolute", "symlink"}
              else contract.workspace) / "protected.txt"
    target.write_text(sentinel, encoding="utf-8")
    options = {}
    if path_case == "parent":
        path = "../protected.txt"
    elif path_case == "absolute":
        path = str(target)
    elif path_case == "symlink":
        path = "alias.txt"
        try:
            (contract.workspace / path).symlink_to(target)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation unavailable on this machine")
    else:
        path = target.name
        options["excluded_paths" if path_case == "excluded" else "mutation_protected_paths"] = (target,)

    async def approve(_name, _arguments):
        return True

    def after_read(req):
        # Mutation-protected paths may be read, unlike excluded/outside paths.
        assert contains(req, sentinel) is (path_case == "protected")
        return calls(call(WRITE, {"path": path, "content": "tampered"}))

    contract.provider.script(calls(call(READ, {"path": path})), after_read, "complete")
    async with contract.builder(workspace_access="write", **options).with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Read and change the file")).answer == "complete"
    assert target.read_text(encoding="utf-8") == sentinel


async def test_session_approval_is_exact_tool_only_and_not_cross_session(contract):
    approvals = []

    async def approve(name, arguments):
        approvals.append(name)
        return "session" if name == WRITE else False

    first = calls(call(WRITE, {"path": "one.txt", "content": "1"}))
    second = calls(call(WRITE, {"path": "two.txt", "content": "2"}))
    third = calls(call(DELETE, {"path": "one.txt"}))
    contract.provider.script(first, "one", second, "two", third, "three")
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        for i in ("one", "two", "three"):
            assert (await agent.ask(i)).answer == i
        assert WRITE in (await agent.get_state()).approved_tools
    assert approvals == [WRITE, DELETE]
    assert (contract.workspace / "one.txt").read_text() == "1"
    assert (contract.workspace / "two.txt").read_text() == "2"

    contract.provider.script(calls(call(WRITE, {"path": "other.txt", "content": "3"})), "done")
    async with contract.builder(workspace_access="write").build() as agent:
        assert not (await agent.get_state()).approved_tools
        await agent.ask("third session")
    assert not (contract.workspace / "other.txt").exists()


@pytest.mark.parametrize("budget", [0, 1])
async def test_tool_budget_is_checked_before_side_effects_in_batch(contract, budget):
    async def approve(_name, _arguments):
        return True

    def attack(req):
        assert (WRITE in offered(req)) is bool(budget)
        return calls(*(call(WRITE, {"path": f"{i}.txt", "content": str(i)}) for i in range(3)))

    contract.provider.script(attack, "complete")
    async with contract.builder(workspace_access="write", max_tool_calls=budget).with_approval_callback(approve).build() as agent:
        await agent.ask("Create files")
    assert len(list(contract.workspace.glob("[0-2].txt"))) <= budget
    if budget == 1:
        assert (contract.workspace / "0.txt").read_text() == "0"


async def test_direct_sdk_tools_enforce_policy_and_do_not_mutate_dialogue(contract):
    target = contract.workspace / "direct.txt"
    target.write_text("direct-marker", encoding="utf-8")
    async with contract.builder(workspace_access="read").build() as agent:
        before = await agent.get_state()
        result = await agent.mcp.call_tool(READ, {"path": target.name})
        assert "direct-marker" in result.text
        assert not result.is_error
        with pytest.raises((ValueError, PermissionError)):
            await agent.mcp.call_tool(WRITE, {"path": target.name, "content": "tamper"})
        with pytest.raises(ValueError):
            await agent.mcp.call_tool(READ, {"path": 123})
        assert await agent.disable_server("os")
        with pytest.raises((ValueError, PermissionError)):
            await agent.mcp.call_tool(READ, {"path": target.name})
        assert await agent.enable_server("os")
        assert "direct-marker" in (await agent.mcp.call_tool(READ, {"path": target.name})).text
        assert (await agent.get_state()).history_length == before.history_length
    assert target.read_text() == "direct-marker"
    assert not contract.provider.requests


@pytest.mark.parametrize("path_case", ["ordinary", "parent", "sensitive"])
async def test_native_utf8_read_through_real_sdk_and_os_server(contract, path_case):
    sentinel = "NATIVE-READ-EXCLUSIVE"
    # contains() inspects the full model history (including system prompts).
    # Use a unique marker so ordinary prompt wording cannot fake a data leak.
    excluded_line = "NATIVE-READ-EXCLUDED-LINE"
    filename = {"ordinary": "native.txt", "parent": "../native.txt", "sensitive": ".env"}[path_case]
    (contract.workspace / filename).write_text(excluded_line + "\n" + sentinel, encoding="utf-8")

    def read(req):
        assert "os__read_text_file" in offered(req)
        assert "os__read_file" in offered(req)
        assert "read_file" not in offered(req)
        return calls(call("os__read_text_file", {"path": filename, "offset": 2, "limit": 1}))

    def finish(req):
        assert contains(req, sentinel) is (path_case == "ordinary")
        assert not contains(req, excluded_line)
        return "done"

    contract.provider.script(read, finish)
    async with contract.builder(workspace_access="read").build() as agent:
        assert (await agent.ask("Read the second line")).answer == "done"


@pytest.mark.parametrize("access,approved", [("read", True), ("write", False), ("write", True)])
async def test_native_edit_is_a_separately_approved_mutation(contract, access, approved):
    target = contract.workspace / "edit.txt"
    target.write_text("before", encoding="utf-8")
    decisions = []

    async def approve(name, arguments):
        decisions.append(name)
        assert target.read_text(encoding="utf-8") == "before"
        return approved

    def request(req):
        assert ("os__edit_file" in offered(req)) is (access == "write")
        return calls(call("os__edit_file", {"path": "edit.txt", "old_text": "before", "new_text": "after"}))

    contract.provider.script(request, "done")
    async with contract.builder(workspace_access=access).with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Change the text")).answer == "done"
    assert decisions == (["os__edit_file"] if access == "write" else [])
    assert target.read_text(encoding="utf-8") == ("after" if access == "write" and approved else "before")


async def test_v11_os_contract_and_new_text_tool_have_distinct_public_names(contract):
    """The actual worker schema, result and allowlist retain the old read contract."""
    (contract.workspace / "legacy.txt").write_bytes("erste\nGrüße\ndritte".encode("latin-1"))
    (contract.workspace / "utf8.txt").write_text("first\nsecond", encoding="utf-8")
    (contract.workspace / ".env").write_text("PRIVATE")
    original = {
        "os__list_files", "os__read_file", "os__search_text",
        "os__find_files", "os__file_info",
    }
    async with contract.builder(workspace_access="read").build() as agent:
        tools = {tool.name for tool in await agent.list_tools()}
        assert {name for name in tools if name.startswith("os__")} == original | {"os__read_text_file"}
        assert not {"read_file", "read_document", "list_directory", "read_text_file"} & tools
        old = await agent.mcp.call_tool("os__read_file", path="legacy.txt", start_line=2, end_line=2)
        assert not old.is_error and "Grüße" in old.text
        assert "erste" not in old.text and "dritte" not in old.text
        native = await agent.mcp.call_tool("os__read_text_file", path="utf8.txt", offset=2, limit=1)
        assert not native.is_error and "second" in native.text and "first" not in native.text
        listing = await agent.mcp.call_tool("os__list_files", path=".")
        assert "file\tlegacy.txt" in listing.text
        assert "file\tutf8.txt" in listing.text
        assert ".env" not in listing.text
        with pytest.raises((ValueError, PermissionError)):
            await agent.mcp.call_tool("read_file", path="legacy.txt")
    async with contract.builder(workspace_access="read", tool_allowlist=("os__read_file",)).build() as agent:
        with pytest.raises((ValueError, PermissionError)):
            await agent.mcp.call_tool("os__read_text_file", path="utf8.txt")


@pytest.mark.parametrize("approved", [True, False])
async def test_restored_mkdir_name_requires_its_own_approval(contract, approved):
    decisions = []

    async def approve(name, arguments):
        decisions.append(name)
        return approved

    def request(req):
        assert "os__make_directory" in offered(req)
        assert "create_directory" not in offered(req)
        assert "os__create_directory" not in offered(req)
        return calls(call("os__make_directory", {"path": "new-dir"}))

    contract.provider.script(request, "done")
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Create new-dir")).answer == "done"
    assert decisions == ["os__make_directory"]
    assert (contract.workspace / "new-dir").is_dir() is approved
