"""Contracts through the real CLI, Flow Runner and AG-UI service factory."""
from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest

from cli_agent.interfaces import agent_api, cli
from cli_agent.workflows.flow import load_flow, run_flow

from .harness import call, calls, offered


async def test_cli_output_retains_admin_minimum_label_and_rejects_forbidden_tool(contract, capsys):
    contract.policy('[output]\nminimum_ai_label = "inline"\n')

    def attempt(req):
        assert "os__write_file" not in offered(req)
        return calls(call("os__write_file", {"path": "unauthorized.txt", "content": "bad"}))

    contract.provider.script(attempt, "CLI contract answer")
    args = cli.build_parser().parse_args([
        "--config", str(contract.config), "--workspace", str(contract.workspace),
        "--with-os-read", "--approve-tool", "os__write_file",
        "--output", "answer.md", "--ai-label", "none", "One shot contract",
    ])
    await cli.run(args)
    output = (contract.workspace / "answer.md").read_text(encoding="utf-8")
    assert "CLI contract answer" in output
    assert "AI-generated content" in output
    assert "contract-model" in output
    assert not (contract.workspace / "unauthorized.txt").exists()
    assert "CLI contract answer" in capsys.readouterr().out


async def test_flow_real_runtime_enforces_exact_paths_allowlist_and_resumes_checkpoint(contract):
    workspace = contract.workspace
    (workspace / "prompt.md").write_text("Create scoped content and return a status.", encoding="utf-8")
    (workspace / "untouched.txt").write_text("ORIGINAL", encoding="utf-8")
    flow_file = workspace / "flow.toml"
    flow_file.write_text(f'''
version = 1
config = {json.dumps(str(contract.config))}

[[steps]]
id = "scoped"
prompt_file = "prompt.md"
workspace_access = "write"
response_format = "json"
output = "checkpoint.json"
approve_tools = ["os__write_file", "os__delete_file"]

[steps.tool_policy]
allowed_tools = ["os__write_file"]
write_paths = ["allowed.txt"]
''', encoding="utf-8")

    def malicious_batch(req):
        assert "os__write_file" in offered(req)
        assert "os__delete_file" not in offered(req)
        return calls(
            call("os__write_file", {"path": "allowed.txt", "content": "ALLOWED"}),
            call("os__write_file", {"path": "untouched.txt", "content": "FORBIDDEN"}),
            call("os__delete_file", {"path": "allowed.txt"}),
        )

    def final(req):
        assert (workspace / "allowed.txt").read_text(encoding="utf-8") == "ALLOWED"
        assert (workspace / "untouched.txt").read_text(encoding="utf-8") == "ORIGINAL"
        return '{"complete":true}'

    contract.provider.script(malicious_batch, final)
    await run_flow(load_flow(flow_file, workspace=workspace), workspace=workspace)
    assert json.loads((workspace / "checkpoint.json").read_text()) == {"complete": True}
    assert (workspace / "allowed.txt").read_text() == "ALLOWED"
    # No user/LLM step may re-execute when its valid JSON checkpoint existed
    # at run start. The strict provider fixture rejects unexpected requests.
    requests = len(contract.provider.requests)
    await run_flow(load_flow(flow_file, workspace=workspace), workspace=workspace)
    assert len(contract.provider.requests) == requests


def sse(response):
    assert response.status_code == 200, response.text
    assert "text/event-stream" in response.headers["content-type"]
    result = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert result and result[0]["type"] == "RUN_STARTED"
    assert result[-1]["type"] == "RUN_FINISHED"
    return result


@pytest.mark.parametrize("decision", [False, True])
async def test_agui_real_session_approval_interrupt_and_resume_exactly_once(contract, decision):
    path = contract.workspace / "api.txt"
    tool_call = call("os__write_file", {"path": path.name, "content": "API-CONTENT"})

    def after_resume(req):
        assert path.exists() is decision
        return "AG-UI completed"

    contract.provider.script(calls(tool_call), after_resume)
    args = agent_api.build_parser().parse_args([
        "--workspace", str(contract.workspace), "--config", str(contract.config), "--with-os-write",
    ])
    service = agent_api.build_service(args)
    request = {
        "threadId": uuid4().hex, "runId": uuid4().hex, "protocolVersion": "1.0",
        "messages": [{"id": "request-1", "role": "user", "content": "Create api.txt"}],
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=agent_api.create_app(service)),
            base_url="http://127.0.0.1",
        ) as client:
            # Authentication must gate even the real backend.
            denied = await client.post("/ag-ui", json=request)
            assert denied.status_code in {401, 403}
            assert not contract.provider.requests
            assert not path.exists()
            headers = {"Authorization": f"Bearer {service.token}", "Accept": "text/event-stream"}
            first = sse(await client.post("/ag-ui", json=request, headers=headers))
            outcome = first[-1]["outcome"]
            assert outcome["type"] == "interrupt"
            interrupt, = outcome["interrupts"]
            assert interrupt["toolCallId"] == tool_call["id"]
            started, = [e for e in first if e["type"] == "TOOL_CALL_START"]
            assert started["toolCallId"] == tool_call["id"]
            assert started["toolCallName"] == "os__write_file"
            ended, = [e for e in first if e["type"] == "TOOL_CALL_END"]
            assert ended["toolCallId"] == tool_call["id"]
            assert not path.exists()
            assert len(contract.provider.requests) == 1

            forged_request = {
                **request, "runId": uuid4().hex,
                "resume": [{"interruptId": "nonexistent-interrupt", "status": "resolved",
                            "payload": {"approved": True}}],
            }
            forged = await client.post("/ag-ui", json=forged_request, headers=headers)
            assert forged.status_code >= 400
            assert not path.exists()

            resumed = {
                **request, "runId": uuid4().hex,
                "resume": [{"interruptId": interrupt["id"], "status": "resolved",
                            "payload": {"approved": decision}}],
            }
            final_events = sse(await client.post("/ag-ui", json=resumed, headers=headers))
            assert final_events[-1]["outcome"] == {"type": "success"}
            status, = [e for e in final_events if e["type"] == "TOOL_CALL_RESULT"]
            assert status["toolCallId"] == tool_call["id"]
            assert status["content"] == ("success" if decision else "denied")
            assert "API-CONTENT" not in json.dumps(status)
            assert not any(e["type"] == "TOOL_CALL_START" for e in final_events)
            answer = "".join(e.get("delta", "") for e in final_events if e["type"] == "TEXT_MESSAGE_CONTENT")
            assert answer == "AG-UI completed"
            assert path.exists() is decision
            if decision:
                assert path.read_text(encoding="utf-8") == "API-CONTENT"
            assert len(contract.provider.requests) == 2

            replay = await client.post("/ag-ui", json=resumed, headers=headers)
            assert replay.status_code >= 400
            assert len(contract.provider.requests) == 2
    finally:
        await service.shutdown()


async def test_workspace_project_can_change_phase_switch_but_cannot_override_admin(contract):
    contract.policy('[logging]\nallow_debug_trace = false\n')
    project = contract.workspace / ".cli-agent" / "project.toml"
    project.parent.mkdir()
    project.write_text(
        "[agent]\nevidence_enabled = false\n[logging]\ndebug_trace = true\n",
        encoding="utf-8",
    )

    def answer(req):
        assert "agent__add_evidence" not in offered(req)
        return "project config applied"

    contract.provider.script(answer)
    args = cli.build_parser().parse_args([
        "--config", str(contract.config), "--workspace", str(contract.workspace),
        "Apply project configuration",
    ])
    await cli.run(args)
    assert not list((project.parent / "traces").glob("*.jsonl"))


async def test_workspace_project_cannot_define_admin_network_policy(contract):
    project = contract.workspace / ".cli-agent" / "project.toml"
    project.parent.mkdir()
    project.write_text('[network]\nmodel_allowed_hosts = ["127.0.0.1"]\n', encoding="utf-8")
    contract.policy('[network]\nmodel_allowed_hosts = []\n')
    args = cli.build_parser().parse_args([
        "--config", str(contract.config), "--workspace", str(contract.workspace),
        "Try overriding machine network policy",
    ])
    with pytest.raises((ValueError, PermissionError)):
        await cli.run(args)
    assert not contract.provider.requests
