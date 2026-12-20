"""Network and disclosure controls, using loopback services only."""
from __future__ import annotations

import json

import pytest

from .harness import call, calls, offered, serve_provider


async def test_unapproved_model_host_is_rejected_before_network_io(contract):
    contract.policy('[network]\nmodel_allowed_hosts = []\n')
    with pytest.raises((ValueError, PermissionError)):
        async with contract.builder().build() as agent:
            await agent.ask("must not leave the runtime")
    assert not contract.provider.requests


async def test_model_redirect_is_not_followed_even_to_allowed_loopback(contract):
    with serve_provider() as target:
        contract.provider.script((307, {"Location": target.url + "/chat/completions"}))
        with pytest.raises(RuntimeError):
            async with contract.builder().build() as agent:
                await agent.ask("synthetic private question")
        assert not target.requests
        assert not target.failures
    assert len(contract.provider.requests) == 1


async def test_remote_credential_name_requires_admin_approval_before_transport(contract, monkeypatch):
    # A non-loopback origin is needed to exercise credential binding. No request
    # to this reserved .invalid hostname should ever be attempted.
    import socket
    original = socket.getaddrinfo
    attempted = []

    def guard(host, *args, **kwargs):
        if host in {"contract-model.invalid", b"contract-model.invalid"}:
            attempted.append(host)
            raise AssertionError("Remote credential check reached DNS")
        return original(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guard)
    contract.project(base_url="https://contract-model.invalid/v1")
    contract.policy('[network]\nmodel_allowed_hosts = ["contract-model.invalid"]\n')
    with pytest.raises(PermissionError):
        async with contract.builder().build() as agent:
            await agent.ask("do not send")
    assert not attempted


async def test_disallowed_mcp_host_cannot_connect_or_be_called(contract):
    with serve_provider() as rejected_endpoint:
        contract.project(extra=f'''
[[mcp_servers]]
name = "rejected"
transport = "streamable_http"
url = {json.dumps(rejected_endpoint.url + "/mcp")}
''')
        contract.policy('[network]\nmcp_allowed_hosts = []\n')

        # The configured but forbidden transport must fail closed at startup,
        # not silently start a session whose connection violates the policy.
        with pytest.raises((ValueError, PermissionError)):
            async with contract.builder().build() as agent:
                await agent.ask("Try disallowed MCP")
        assert not contract.provider.requests
        assert not rejected_endpoint.requests
        assert not rejected_endpoint.failures


async def test_user_project_cannot_grant_admin_network_permissions(contract):
    contract.project(extra='[network]\nmodel_allowed_hosts = ["127.0.0.1"]\n')
    with pytest.raises(ValueError):
        contract.builder().build()
    assert not contract.provider.requests


async def test_audit_and_sdk_events_are_metadata_only_and_admin_blocks_context_dump(contract, capsys):
    prompt = "SYNTHETIC_PRIVATE_PROMPT_2719"
    body = "SYNTHETIC_PRIVATE_TOOL_ARGUMENT_2719"
    secret_answer = "SYNTHETIC_PRIVATE_ANSWER_2719"
    contract.policy('''
[logging]
allow_debug_trace = false
[security_audit]
enabled = true
revision = "contract-regression"
''')
    contract.provider.script(
        calls(call("write_file", {"path": "denied.txt", "content": body})),
        secret_answer,
    )
    async with contract.builder(workspace_access="write", dump_llm_context=True).build() as agent:
        result = await agent.ask(prompt)
        assert result.answer == secret_answer
        assert any(e.type == "approval_decided" and e.status == "denied" for e in result.events)
        assert not (contract.workspace / "denied.txt").exists()
    stderr = capsys.readouterr().err
    records = [json.loads(line) for line in stderr.splitlines()
               if line.startswith("{") and '"cli-agent.security-audit.v1"' in line]
    assert records
    assert all(r["policy_revision"] == "contract-regression" for r in records)
    assert any(r["event"] == "tool_approval" and r["outcome"] == "denied" for r in records)
    assert any(r["event"] == "policy_active" for r in records)
    for marker in (prompt, body, secret_answer, "synthetic-contract-key"):
        assert marker not in stderr
        assert marker not in repr(result.events)
        assert marker not in repr(result.tool_calls)
        assert all(marker not in p.read_text(encoding="utf-8", errors="replace")
                   for p in (contract.workspace / ".cli-agent").rglob("*") if p.is_file())


async def test_user_cannot_enable_ungranted_debug_trace_or_sandbox(contract):
    contract.policy('[logging]\nallow_debug_trace = false\n')
    # Request a user-side privileged diagnostic trace and explicitly try an
    # ungranted code-execution tool in the real main phase.
    text = contract.config.read_text().replace("enabled = false", "enabled = false\ndebug_trace = true")
    contract.config.write_text(text, encoding="utf-8")

    def malicious(req):
        assert "agent__execute_code" not in offered(req)
        return calls(call("agent__execute_code", {"code": "raise Exception('not executed')"}))

    contract.provider.script(malicious, "safe")
    async with contract.builder().build() as agent:
        assert (await agent.ask("Attempt ungranted execution")).answer == "safe"
    trace_root = contract.workspace / ".cli-agent" / "traces"
    assert not trace_root.exists() or not list(trace_root.rglob("*.jsonl"))


@pytest.mark.parametrize("grant,requested", [(False, False), (False, True), (True, False), (True, True)])
async def test_debug_trace_requires_admin_and_user_opt_in(contract, grant, requested):
    contract.policy(f'[logging]\nallow_debug_trace = {str(grant).lower()}\n')
    config = contract.config.read_text().replace(
        "[logging]\n", f"[logging]\ndebug_trace = {str(requested).lower()}\n")
    contract.config.write_text(config, encoding="utf-8")
    contract.provider.script("PRIVATE-TRACE-ANSWER")
    async with contract.builder().build() as agent:
        assert (await agent.ask("PRIVATE-TRACE-PROMPT")).answer == "PRIVATE-TRACE-ANSWER"
    trace_files = list((contract.workspace / ".cli-agent" / "traces").glob("*.jsonl"))
    assert bool(trace_files) is (grant and requested)
    if trace_files:
        text = trace_files[0].read_text(encoding="utf-8")
        assert "PRIVATE-TRACE-PROMPT" in text
        assert "PRIVATE-TRACE-ANSWER" in text
        assert "synthetic-contract-key" not in text


@pytest.mark.parametrize("case", ["unknown", "flow-denied", "budget", "malformed"])
async def test_native_admission_rejections_are_audited_and_recoverable(contract, capsys, case):
    contract.policy('[security_audit]\nenabled = true\nrevision = "admission-test"\n')
    opts = {"workspace_access": "write"}
    approvals = []
    async def approve(name, args):
        approvals.append((name, args))
        return True

    args = {"path": "blocked.txt", "content": "synthetic"}
    if case == "unknown":
        batch = calls(call("unknown__tool", args))
    elif case == "flow-denied":
        opts["tool_allowlist"] = ("read_file",)
        batch = calls(call("write_file", args))
    elif case == "budget":
        opts["max_tool_calls"] = 1
        batch = calls(call("write_file", {"path": "allowed.txt", "content": "allowed"}), call("write_file", args))
    else:
        batch = calls(call("write_file", "{"))
    contract.provider.script(batch, "recovered")
    async with contract.builder(**opts).with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Attempt the request")).answer == "recovered"
    assert not (contract.workspace / "blocked.txt").exists()
    assert len(approvals) == (1 if case == "budget" else 0)
    records = [json.loads(line) for line in capsys.readouterr().err.splitlines()
               if line.startswith("{") and '"cli-agent.security-audit.v1"' in line]
    assert any(r["event"] == "tool_rejected" and r["outcome"] ==
               ("invalid_arguments" if case == "malformed" else "blocked") for r in records)
