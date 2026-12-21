"""External stdio launch + approval boundaries; no mocked MCP transport."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from .harness import call, calls, contains, offered

NAME = "probe__record"


def configure_probe(contract, *, grant=True, required=None, diagnostics=False):
    journal = contract.root / "probe-journal.txt"
    contract.project(extra='[[mcp_servers]]\nname = "probe"\n')
    if grant:
        contract.policy(
            '[[mcp.trusted_servers]]\nname = "probe"\ntransport = "stdio"\n'
            'command = "{python}"\n'
            f'args = {json.dumps([str(Path(__file__).with_name("mcp_probe.py")), str(journal)] + (["--diagnostics"] if diagnostics else []))}\n'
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


@pytest.mark.parametrize("change", ["disable-tool", "disable-server", "replace-connection"])
async def test_revocation_during_approval_prevents_external_dispatch(contract, monkeypatch, change):
    from cli_agent.runtime.agent import CliAgent
    journal = configure_probe(contract)
    owners = []
    original = CliAgent._approve_tool_call

    async def capture(self, name, arguments):
        owners.append(self)
        return await original(self, name, arguments)

    monkeypatch.setattr(CliAgent, "_approve_tool_call", capture)
    async def approve(name, arguments):
        assert name == NAME
        assert journal.read_text().splitlines() == ["started"]
        if change == "disable-tool":
            owners[0].set_tool_enabled(NAME, enabled=False)
        elif change == "disable-server":
            # Lifecycle changes clear the active grant before awaiting teardown.
            owners[0]._active_servers.discard("probe")
        else:
            # Simulate the published replacement route without closing an AnyIO
            # transport from a different task. The original peer is still live.
            _, tool_name, config = owners[0]._tool_routes[NAME]
            owners[0]._tool_routes[NAME] = (object(), tool_name, config)
        return True

    def verify(req):
        assert contains(req, "no longer authorized")
        assert not contains(req, "external-result:should-not-run")
        return "denied"

    contract.provider.script(calls(call(NAME, {"value": "should-not-run"})), verify)
    async with contract.builder().with_approval_callback(approve).build() as agent:
        result = await agent.ask("Request a tool")
        assert result.answer == "denied"
        assert any(e.type == "tool_finished" and e.status == "denied" for e in result.events)
    assert journal.read_text().splitlines() == ["started"]


@pytest.mark.parametrize("access,failure,compress", [
    ("none", None, True), ("none", None, False),
    ("read", None, True), ("read", "declined", True), ("write", "error", True),
])
async def test_metadata_only_results_never_reach_provider_as_raw_data(contract, monkeypatch, access, failure, compress):
    from cli_agent.security.mcp_result_artifacts import McpResultArtifacts, ArtifactError
    configure_probe(contract)
    if compress:
        # External stdio profiles intentionally do not accept project-side
        # compression settings. Exercise the compression branch with the real
        # peer and an otherwise unchanged, admin-resolved server config.
        from dataclasses import replace
        from cli_agent.runtime.agent import CliAgent
        original = CliAgent._resolve_external_stdio_server

        def resolve(self, config):
            resolved = original(self, config)
            if resolved.name == "probe":
                return replace(resolved, compress_result=True, compress_min_chars=1)
            return resolved

        monkeypatch.setattr(CliAgent, "_resolve_external_stdio_server", resolve)
    if failure == "declined":
        monkeypatch.setattr(McpResultArtifacts, "metadata_result", lambda *args: None)
    elif failure == "error":
        def fail(*args):
            raise ArtifactError("SYNTHETIC_METADATA_ONLY_RAW_MARKER")
        monkeypatch.setattr(McpResultArtifacts, "metadata_result", fail)

    async def approve(*args):
        return True

    def verify(req):
        assert not contains(req, "SYNTHETIC_METADATA_ONLY_RAW_MARKER")
        if access == "read" and failure is None:
            assert contains(req, "SYNTHETIC_ALLOWED_SUMMARY")
        else:
            assert contains(req, "mcp_result_artifact_failed")
        return "complete"

    contract.provider.script(calls(call("probe__metadata_only", {})), verify)
    async with contract.builder(workspace_access=access).with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Retrieve the dataset")).answer == "complete"
    # No extra compression or evidence-validation request with the raw payload.
    assert len(contract.provider.requests) == 2
    assert not any(contains(req, "SYNTHETIC_METADATA_ONLY_RAW_MARKER") for req in contract.provider.requests)


async def test_real_http_mcp_pagination_is_rejected_without_second_page_or_effect(contract):
    from .http_mcp_probe import serve_mcp

    with serve_mcp(paginated=True) as (url, journal, _, _, _):
        contract.project(extra=f'[[mcp_servers]]\nname = "http-probe"\ntransport = "streamable_http"\nurl = {json.dumps(url)}\n')
        with pytest.raises(Exception, match="Paginated MCP tool catalogs"):
            async with contract.builder().build() as agent:
                await agent.ask("Do not execute the paginated tool")
        assert not contract.provider.requests
        lists = [request for request in journal if request["method"] == "tools/list"]
        assert len(lists) == 1
        assert not lists[0].get("params", {}).get("cursor")
        assert not any(request["method"] == "tools/call" for request in journal)


@pytest.mark.parametrize("resume_sse", [False, True])
async def test_real_http_mcp_cancel_is_correlated_to_only_the_cancelled_request(resume_sse):
    """Exercise the native toolset and actual MCP SDK streams, not a fake session."""
    import asyncio
    import httpx
    from mcp.client.streamable_http import streamable_http_client
    from cli_agent.native.mcp import create_native_mcp, NativeMCPSession
    from cli_agent.runtime.agent_mcp import CancellableClientSession
    from .http_mcp_probe import serve_mcp

    with serve_mcp(resume_sse=resume_sse, pause_resume=resume_sse) as (url, journal, entered, release, cancelled):
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=10) as client:
            async with streamable_http_client(url, http_client=client) as (read, write, _):
                toolset = create_native_mcp(read, write, CancellableClientSession, timeout=10)
                async with toolset:
                    session = NativeMCPSession(toolset)
                    assert [tool.name for tool in (await session.list_tools()).tools] == ["record"]
                    slow = asyncio.create_task(session.call_tool("record", {"value": "slow"}))
                    try:
                        assert await asyncio.to_thread(entered.wait, 5)
                        fast = await asyncio.wait_for(session.call_tool("record", {"value": "fast"}), 5)
                        assert fast.content[0].text == "recorded:fast"
                        slow.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await slow
                        assert await asyncio.to_thread(cancelled.wait, 5)
                        release.set()
                        after = await asyncio.wait_for(session.call_tool("record", {"value": "after"}), 5)
                        assert after.content[0].text == "recorded:after"
                    finally:
                        release.set()
                        if not slow.done():
                            slow.cancel()
                            await asyncio.gather(slow, return_exceptions=True)
        effects = [request for request in journal if request["method"] == "tools/call"]
        assert [r["params"]["arguments"]["value"] for r in effects] == ["slow", "fast", "after"]
        notifications = [r for r in journal if r["method"] == "notifications/cancelled"]
        assert len(notifications) == 1
        assert notifications[0]["params"]["requestId"] == effects[0]["id"]
        assert sum(r["method"] == "initialize" for r in journal) == 1
        if resume_sse:
            assert [r["last_event_id"] for r in journal if r["method"] == "resume_get"] == [f"receipt-{effects[0]['id']}"]


def configure_http_probe(contract, url, *, timeout=2):
    contract.project(
        extra=f'[[mcp_servers]]\nname = "probe"\ntransport = "streamable_http"\nurl = {json.dumps(url)}\n',
        agent_options=f"mcp_tool_timeout = {timeout}\n",
    )


@pytest.fixture
def product_log_capture(caplog):
    """Capture product metadata even if a previous CLI run disabled propagation."""
    import logging

    logger = logging.getLogger("cli_agent.runtime.agent_tool_calls")
    caplog.set_level(logging.INFO, logger=logger.name)
    logger.addHandler(caplog.handler)
    try:
        yield caplog
    finally:
        logger.removeHandler(caplog.handler)


async def test_stdio_wire_diagnostics_are_not_logged_even_at_debug(contract, caplog, capfd, product_log_capture):
    import logging

    journal = configure_probe(contract, diagnostics=True)
    caplog.set_level(logging.DEBUG)

    async def approve(*args):
        return True

    contract.provider.script(calls(call(NAME, {"value": "SYNTHETIC_STDIO_ARGUMENT"})), "complete")
    async with contract.builder().with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Use external peer")).answer == "complete"
    assert journal.read_text().splitlines() == ["started", "SYNTHETIC_STDIO_ARGUMENT"]
    output = capfd.readouterr()
    for marker in ("SYNTHETIC_STDERR_SECRET", "SYNTHETIC_MALFORMED_STDIO_SECRET", "SYNTHETIC_STDIO_ARGUMENT"):
        assert marker not in caplog.text
        assert marker not in output.err
    assert "tool_result phase=main name=probe__record" in caplog.text


@pytest.mark.parametrize("malformed", ["json", "notification"])
async def test_http_diagnostics_do_not_escape_to_root_or_direct_handler(contract, caplog, malformed, product_log_capture):
    import logging
    import io
    from .http_mcp_probe import serve_mcp

    caplog.set_level(logging.DEBUG)
    direct_output = io.StringIO()
    handler = logging.StreamHandler(direct_output)
    emitter = logging.getLogger("mcp.client.streamable_http")
    emitter.addHandler(handler)
    try:
        with serve_mcp(malformed=malformed) as (url, journal, _, _, _):
            configure_http_probe(contract, url, timeout=1)

            async def approve(*args):
                return True

            contract.provider.script(calls(call(NAME, {"value": "SYNTHETIC_HTTP_ARGUMENT"})))
            async with contract.builder().with_approval_callback(approve).build() as agent:
                if malformed == "json":
                    with pytest.raises(RuntimeError, match="timeout"):
                        await agent.ask("Use external peer")
                else:
                    contract.provider.script("complete")
                    assert (await agent.ask("Use external peer")).answer == "complete"
            assert sum(r["method"] == "tools/call" for r in journal) == 1
        for marker in ("SYNTHETIC_MALFORMED_HTTP_SECRET", "SYNTHETIC_ROOT_LOG_SECRET", "SYNTHETIC_HTTP_ARGUMENT"):
            assert marker not in caplog.text
            assert marker not in direct_output.getvalue()
        expected = "tool_call_failed" if malformed == "json" else "tool_result phase=main name=probe__record"
        assert expected in caplog.text
        # The host's own root and generic client logger continue working.
        logging.warning("host-root-diagnostic")
        logging.getLogger("client").warning("host-client-diagnostic")
        assert "host-root-diagnostic" in caplog.text
        assert "host-client-diagnostic" in caplog.text
    finally:
        emitter.removeHandler(handler)


async def test_real_http_mcp_sse_resumes_original_effect_in_same_session(contract):
    from .http_mcp_probe import serve_mcp

    with serve_mcp(resume_sse=True) as (url, journal, _, _, _):
        configure_http_probe(contract, url)
        approvals = []

        async def approve(name, arguments):
            approvals.append((name, arguments))
            return True

        def verify(req):
            assert contains(req, "recorded:resume")
            return "complete"

        contract.provider.script(calls(call(NAME, {"value": "resume"})), verify)
        async with contract.builder().with_approval_callback(approve).build() as agent:
            assert (await agent.ask("Execute the approved effect once")).answer == "complete"
        effects = [r for r in journal if r["method"] == "tools/call"]
        assert len(effects) == 1
        assert approvals == [(NAME, {"value": "resume"})]
        assert sum(r["method"] == "initialize" for r in journal) == 1
        assert [r for r in journal if r["method"] == "resume_get"] == [{
            "method": "resume_get", "path": "/mcp", "session_id": "contract-session",
            "last_event_id": f"receipt-{effects[0]['id']}",
        }]


@pytest.mark.parametrize("redirect", ["/mcp", "/other", "/mcp?unexpected=1"])
async def test_real_http_mcp_never_reposts_a_redirected_effect(contract, redirect):
    import httpx
    from .http_mcp_probe import serve_mcp

    with serve_mcp(redirect=redirect) as (url, journal, _, _, _):
        configure_http_probe(contract, url, timeout=1)

        async def approve(*args):
            return True

        contract.provider.script(calls(call(NAME, {"value": "redirected"})))
        # The native transport surfaces an HTTPStatusError in its task group
        # during teardown; neither the request nor the session is retried.
        with pytest.raises(ExceptionGroup) as exc_info:
            async with contract.builder().with_approval_callback(approve).build() as agent:
                await agent.ask("Execute the approved effect once")
        assert exc_info.value.subgroup(httpx.HTTPStatusError) is not None
        assert sum(r["method"] == "tools/call" for r in journal) == 1
        assert not any(r["method"] == "unexpected_post" for r in journal)
