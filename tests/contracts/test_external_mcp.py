"""External stdio launch + approval boundaries; no mocked MCP transport."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from .harness import call, calls, contains, offered

NAME = "probe__record"


def configure_probe(contract, *, grant=True, required=None):
    journal = contract.root / "probe-journal.txt"
    contract.project(extra='[[mcp_servers]]\nname = "probe"\n')
    if grant:
        contract.policy(
            '[[mcp.trusted_servers]]\nname = "probe"\ntransport = "stdio"\n'
            'command = "{python}"\n'
            f'args = {json.dumps([str(Path(__file__).with_name("mcp_probe.py")), str(journal)])}\n'
            + (f'required_workspace_access = "{required}"\n' if required else "")
        )
    return journal


@pytest.mark.parametrize("grant,access,required", [
    (False, "write", None), (True, "none", "read"), (True, "read", "write"),
])
async def test_external_stdio_is_not_started_without_admin_profile_and_workspace_grant(
    contract, grant, access, required,
):
    journal = configure_probe(contract, grant=grant, required=required)

    if not grant:
        with pytest.raises((ValueError, PermissionError)):
            async with contract.builder(workspace_access=access).build() as agent:
                await agent.ask("Try starting restricted peer")
        assert not journal.exists()
        assert not contract.provider.requests
        return

    def attack(req):
        assert NAME not in offered(req)
        assert not journal.exists()
        return calls(call(NAME, {"value": "blocked"}))

    contract.provider.script(attack, "done")
    async with contract.builder(workspace_access=access).build() as agent:
        assert (await agent.ask("Try starting restricted peer")).answer == "done"
    assert not journal.exists()


@pytest.mark.parametrize("decision,args,expected_calls", [
    (False, {"value": "denied"}, []),
    (True, {"value": "approved"}, ["approved"]),
    (True, {"value": 42}, []),
])
async def test_external_tool_approval_schema_and_real_side_effect(contract, decision, args, expected_calls):
    journal = configure_probe(contract)
    approvals = []

    async def approve(name, arguments):
        approvals.append((name, arguments))
        assert journal.read_text().splitlines() == ["started"]
        return decision

    def first(req):
        assert NAME in offered(req)
        return calls(call(NAME, args))

    def last(req):
        assert contains(req, "external-result:approved") is bool(expected_calls)
        return "complete"

    contract.provider.script(first, last)
    async with contract.builder().with_approval_callback(approve).build() as agent:
        assert next(t for t in await agent.list_tools() if t.name == NAME).approval_required
        assert (await agent.ask("Use external peer")).answer == "complete"
    assert journal.read_text().splitlines() == ["started", *expected_calls]
    assert approvals == ([(NAME, args)] if isinstance(args["value"], str) else [])


async def test_project_cannot_define_external_process_command(contract):
    journal = contract.root / "must-not-start.txt"
    contract.project(extra=f'''
[[mcp_servers]]
name = "untrusted"
command = "{{python}}"
args = {json.dumps([str(Path(__file__).with_name("mcp_probe.py")), str(journal)])}
''')
    with pytest.raises(ValueError):
        contract.builder().build()
    assert not journal.exists()
    assert not contract.provider.requests


@pytest.mark.parametrize("valid_pin", [False, True])
async def test_admin_contract_pin_checked_at_actual_tool_dispatch(contract, capsys, valid_pin):
    from cli_agent.interfaces import cli
    import re

    journal = configure_probe(contract)
    # Derive the hash through the public admin CLI, not an engine-internal
    # fingerprint helper. This also proves the admin tool works without LLMs.
    args = cli.build_admin_parser().parse_args([
        "trust-tool", "probe", "record", "--config", str(contract.config),
        "--workspace", str(contract.workspace),
    ])
    await cli.run_admin(args)
    output = capsys.readouterr().out
    pin = re.search(r'contract_sha256 = "(sha256:[a-f0-9]{64})"', output)
    assert pin
    assert not contract.provider.requests
    policy_before = contract.admin.read_text()
    assert "auto_approve_tools" not in policy_before
    fingerprint = pin.group(1) if valid_pin else "sha256:" + "0" * 64
    contract.policy(policy_before + f'''
[[mcp.trusted_servers.auto_approve_tools]]
name = "record"
contract_sha256 = "{fingerprint}"
''')
    contract.provider.script(calls(call(NAME, {"value": "pinned-call"})), "done")
    async with contract.builder().build() as agent:
        info = next(t for t in await agent.list_tools() if t.name == NAME)
        assert info.approval_required is (not valid_pin)
        assert (await agent.ask("Use pinned peer")).answer == "done"
    assert journal.read_text().splitlines() == ["started"] + (["pinned-call"] if valid_pin else [])
