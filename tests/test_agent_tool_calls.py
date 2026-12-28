from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from cli_agent.security.tool_arguments import parse_tool_arguments

import cli_agent.runtime.agent_tool_calls as agent_tool_calls_module
from cli_agent.context.agent_knowledge import _KnowledgeRunState
from cli_agent.runtime.agent_tool_calls import process_tool_calls
from cli_agent.settings.config import LoggingConfig, McpServerConfig


class FakeSession:
    def __init__(self, result=None, *, error: Exception | None = None) -> None:
        self.result = result or SimpleNamespace(content=[])
        self.error = error
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.error is not None:
            raise self.error
        return self.result


class ToolAgent:
    def __init__(self, *, approval=True, schemas=None) -> None:
        self.logging_config = LoggingConfig()
        self.approval = approval
        self.schemas = schemas or {}
        self.approvals: list[tuple[str, dict]] = []
        self.compressions = []

    def _append_tool_error(self, messages, tool_call, tool_name, message):
        tool_message = {
            "role": "tool",
            "content": f"FEHLER: {message}",
        }
        if tool_call.get("id"):
            tool_message["tool_call_id"] = tool_call["id"]
        else:
            tool_message["tool_name"] = str(tool_name)
        messages.append(tool_message)
        return tool_message

    def _tool_input_schema(self, exposed_name, *, phase):
        del phase
        return self.schemas.get(exposed_name, {"type": "object"})

    def _requires_approval(self, server_config, tool_name, exposed_name=None):
        return not getattr(server_config, "built_in", False)

    async def _approve_tool_call(self, tool_name, arguments):
        self.approvals.append((tool_name, arguments))
        return self.approval

    async def _compress_tool_result(self, **kwargs):
        self.compressions.append(kwargs)
        return "compressed"



def _tool_call(name: str, arguments, *, call_id: str = "call-1") -> dict:
    return {
        "id": call_id,
        "function": {"name": name, "arguments": arguments},
    }


def _run(*, agent, tool_calls, routes=None, enabled=None, phase="main", state=None,
         max_calls=10, calls=0, max_concept_reads=None, selection_only=False):
    assistant = {"role": "assistant", "content": "", "tool_calls": tool_calls}
    messages = [{"role": "system", "content": "system"}, assistant]
    transient = []
    result = asyncio.run(
        process_tool_calls(
            agent,
            assistant_message=assistant,
            messages=messages,
            tool_calls=tool_calls,
            routes=routes or {},
            enabled_server_names=enabled,
            max_tool_calls=max_calls,
            phase=phase,
            knowledge_state=state,
            max_concept_reads=max_concept_reads,
            calls=calls,
            knowledge_selection_only_mode=selection_only,
            transient_rejections=transient,
        )
    )
    return result, messages, transient


def test_unknown_tool_is_rejected_without_execution() -> None:
    agent = ToolAgent()
    call = _tool_call("missing__tool", {})
    (calls, _), messages, transient = _run(agent=agent, tool_calls=[call])
    assert calls == 1
    assert transient
    assert "does not exist" in messages[-1]["content"]


def test_non_object_json_arguments_are_rejected() -> None:
    agent = ToolAgent()
    call = _tool_call("server__read", "[1, 2]")
    session = FakeSession()
    config = McpServerConfig(name="server", command="unused", built_in=True)
    routes = {"server__read": (session, "read", config)}
    _result, messages, transient = _run(agent=agent, tool_calls=[call], routes=routes)
    assert session.calls == []
    assert transient
    assert "JSON object" in messages[-1]["content"]



@pytest.mark.parametrize("raw", [
    None, False, 0, [], "", " ", "null", "false", "0", "[]", '""',
    '{"x":', '{"x": NaN}', '{"x": 1, "x": 2}',
])
def test_invalid_argument_envelope_never_reaches_noarg_tool(raw) -> None:
    agent = ToolAgent(approval=True)
    session = FakeSession()
    config = McpServerConfig(name="external", command="unused")
    call = _tool_call("external__run", raw)
    (_, _), messages, transient = _run(
        agent=agent, tool_calls=[call], routes={"external__run": (session, "run", config)},
    )
    assert session.calls == []
    assert agent.approvals == []
    assert transient
    assert "JSON" in messages[-1]["content"]


@pytest.mark.parametrize("raw", [{}, "{}", '{"nested": [true, null, 0]}'])
def test_valid_object_arguments_are_accepted(raw):
    assert isinstance(parse_tool_arguments(raw), dict)

def test_disabled_server_tool_is_rejected() -> None:
    agent = ToolAgent()
    session = FakeSession()
    config = McpServerConfig(name="server", command="unused", built_in=True)
    routes = {"server__read": (session, "read", config)}
    call = _tool_call("server__read", {})
    _result, messages, transient = _run(
        agent=agent,
        tool_calls=[call],
        routes=routes,
        enabled=set(),
    )
    assert session.calls == []
    assert transient
    assert "disabled" in messages[-1]["content"]


def test_schema_invalid_arguments_are_rejected_before_approval_and_execution() -> None:
    schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
        "additionalProperties": False,
    }
    agent = ToolAgent(approval=True, schemas={"external__search": schema})
    session = FakeSession()
    config = McpServerConfig(name="external", command="unused")
    routes = {"external__search": (session, "search", config)}
    call = _tool_call("external__search", {"query": "test", "extra": "data"})

    _result, messages, transient = _run(agent=agent, tool_calls=[call], routes=routes)

    assert session.calls == []
    assert agent.approvals == []
    assert transient
    assert "input schema" in messages[-1]["content"]


def test_external_tool_requires_approval_and_denial_prevents_execution() -> None:
    agent = ToolAgent(approval=False)
    session = FakeSession()
    config = McpServerConfig(name="external", command="unused")
    routes = {"external__run": (session, "run", config)}
    call = _tool_call("external__run", {"x": 1})
    _result, messages, transient = _run(agent=agent, tool_calls=[call], routes=routes)
    assert agent.approvals == [("external__run", {"x": 1})]
    assert session.calls == []
    assert transient
    assert "user approval" in messages[-1]["content"]


def test_approved_external_tool_is_executed_and_result_is_appended() -> None:
    result = SimpleNamespace(
        content=[SimpleNamespace(text="result text")],
        isError=False,
    )
    agent = ToolAgent(approval=True)
    session = FakeSession(result)
    config = McpServerConfig(name="external", command="unused")
    routes = {"external__run": (session, "run", config)}
    call = _tool_call("external__run", {"x": 1})
    (calls, notice), messages, transient = _run(agent=agent, tool_calls=[call], routes=routes)
    assert calls == 1
    assert notice is False
    assert transient == []
    assert session.calls == [("run", {"x": 1})]
    assert messages[-1] == {
        "role": "tool",
        "content": "result text",
        "tool_call_id": "call-1",
    }


def test_tool_call_limit_is_enforced_before_execution() -> None:
    agent = ToolAgent()
    call = _tool_call("server__read", {})
    session = FakeSession()
    config = McpServerConfig(name="server", command="unused", built_in=True)
    routes = {"server__read": (session, "read", config)}
    with pytest.raises(RuntimeError, match="nach 1 Tool-Aufrufen"):
        _run(agent=agent, tool_calls=[call], routes=routes, max_calls=1, calls=1)
    assert session.calls == []


def test_knowledge_parallel_calls_only_execute_first() -> None:
    agent = ToolAgent()
    result = SimpleNamespace(
        structuredContent={"internal_links": []},
        content=[],
        isError=False,
    )
    session = FakeSession(result)
    config = McpServerConfig(name="okf", command="unused", built_in=True)
    routes = {
        "okf__knowledge_index": (session, "knowledge_index", config),
        "okf__knowledge_read": (session, "knowledge_read", config),
    }
    state = _KnowledgeRunState(
        allowed_calls={".": {"knowledge_index"}, "a.md": {"knowledge_read"}}
    )
    calls = [
        _tool_call("okf__knowledge_index", {"path": "."}, call_id="first"),
        _tool_call("okf__knowledge_read", {"path": "a.md"}, call_id="second"),
    ]
    _result, messages, transient = _run(
        agent=agent,
        tool_calls=calls,
        routes=routes,
        phase="knowledge",
        state=state,
    )
    assert session.calls == [("knowledge_index", {"path": "."})]
    assert len(transient) == 1
    assert "exactly one" in messages[-2]["content"] or "exactly one" in transient[0][2]["content"]


def test_knowledge_undiscovered_path_is_rejected() -> None:
    agent = ToolAgent()
    session = FakeSession()
    config = McpServerConfig(name="okf", command="unused", built_in=True)
    routes = {"okf__knowledge_read": (session, "knowledge_read", config)}
    state = _KnowledgeRunState(allowed_calls={"known.md": {"knowledge_read"}})
    call = _tool_call("okf__knowledge_read", {"path": "invented.md"})
    _result, messages, transient = _run(
        agent=agent,
        tool_calls=[call],
        routes=routes,
        phase="knowledge",
        state=state,
    )
    assert session.calls == []
    assert transient
    assert "did not offer" in messages[-1]["content"]


def test_duplicate_successful_knowledge_call_is_rejected() -> None:
    agent = ToolAgent()
    session = FakeSession()
    config = McpServerConfig(name="okf", command="unused", built_in=True)
    routes = {"okf__knowledge_read": (session, "knowledge_read", config)}
    state = _KnowledgeRunState(allowed_calls={"a.md": {"knowledge_read"}})
    state.seen_calls.add(("knowledge_read", '{"path":"a.md"}'))
    call = _tool_call("okf__knowledge_read", {"path": "a.md"})
    _result, messages, transient = _run(
        agent=agent,
        tool_calls=[call],
        routes=routes,
        phase="knowledge",
        state=state,
    )
    assert session.calls == []
    assert transient
    assert "already completed successfully" in messages[-1]["content"]


def test_successful_knowledge_read_registers_concept_and_hides_repository_id() -> None:
    structured = {
        "path": "a.md",
        "kind": "concept",
        "content": "full text",
        "warning": None,
        "summary": {"concept_id": "a", "title": "A"},
        "internal_links": [],
    }
    result = SimpleNamespace(
        structuredContent=structured,
        content=[],
        isError=False,
    )
    agent = ToolAgent()
    session = FakeSession(result)
    config = McpServerConfig(name="okf", command="unused", built_in=True)
    routes = {"okf__knowledge_read": (session, "knowledge_read", config)}
    state = _KnowledgeRunState(allowed_calls={"a.md": {"knowledge_read"}})
    call = _tool_call("okf__knowledge_read", {"path": "a.md"})
    (_calls, notice), messages, _ = _run(
        agent=agent,
        tool_calls=[call],
        routes=routes,
        phase="knowledge",
        state=state,
        max_concept_reads=1,
    )
    assert notice is True
    assert len(state.concepts) == 1
    token = next(iter(state.concepts))
    payload = json.loads(messages[-1]["content"])
    assert payload["agent_selection"]["token"] == token
    assert payload["agent_selection"]["path"] == "a.md"
    assert "concept_id" not in json.dumps(payload)
    assert state.successful_followup_calls == 1


def test_compression_failure_falls_back_to_original_result() -> None:
    class FailingCompressionAgent(ToolAgent):
        async def _compress_tool_result(self, **kwargs):
            raise RuntimeError("compression failed")

    text = "x" * 50
    result = SimpleNamespace(content=[SimpleNamespace(text=text)], isError=False)
    agent = FailingCompressionAgent()
    session = FakeSession(result)
    config = McpServerConfig(
        name="server",
        command="unused",
        built_in=True,
        compress_result=True,
        compress_min_chars=10,
    )
    routes = {"server__read": (session, "read", config)}
    call = _tool_call("server__read", {})
    _result, messages, _ = _run(agent=agent, tool_calls=[call], routes=routes)
    assert messages[-1]["content"] == text


def test_tool_call_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SlowSession:
        async def call_tool(self, name, arguments):
            del name, arguments
            await asyncio.sleep(1)
            return SimpleNamespace(content=[], isError=False)

    monkeypatch.setattr(
        agent_tool_calls_module,
        "MCP_TOOL_CALL_TIMEOUT_SECONDS",
        0.01,
    )
    agent = ToolAgent()
    config = McpServerConfig(name="server", command="unused", built_in=True)
    routes = {"server__read": (SlowSession(), "read", config)}
    call = _tool_call("server__read", {})

    with pytest.raises(RuntimeError, match="MCP-Tool 'server__read' exceeded the timeout of 0\\.01 seconds\\."):
        _run(agent=agent, tool_calls=[call], routes=routes)


def test_tool_exception_is_propagated() -> None:
    agent = ToolAgent()
    session = FakeSession(error=ValueError("boom"))
    config = McpServerConfig(name="server", command="unused", built_in=True)
    routes = {"server__read": (session, "read", config)}
    call = _tool_call("server__read", {})
    with pytest.raises(ValueError, match="boom"):
        _run(agent=agent, tool_calls=[call], routes=routes)


def test_knowledge_rejection_suggests_only_discovered_index_directory() -> None:
    agent = ToolAgent()
    session = FakeSession()
    config = McpServerConfig(name="okf", command="unused", built_in=True)
    routes = {"okf__knowledge_index": (session, "knowledge_index", config)}
    state = _KnowledgeRunState(allowed_calls={"area": {"knowledge_index"}})
    call = _tool_call("okf__knowledge_index", {"path": "area/index.md"})
    _result, messages, _ = _run(
        agent=agent, tool_calls=[call], routes=routes, phase="knowledge", state=state,
    )
    assert session.calls == []
    assert '"arguments": {"path": "area"}' in messages[-1]["content"]


def test_knowledge_compression_preserves_navigation_and_selection() -> None:
    links = [{"path": "area", "next_tool": "knowledge_index", "exists": True}]
    raw = {"path": "a.md", "kind": "concept", "content": "full text " * 20,
           "internal_links": links, "summary": {"title": "A"}, "warning": None}
    session = FakeSession(SimpleNamespace(structuredContent=raw, content=[], isError=False))
    config = McpServerConfig(name="okf", command="unused", built_in=True,
                             compress_result=True, compress_min_chars=10)
    agent = ToolAgent()
    state = _KnowledgeRunState(allowed_calls={"a.md": {"knowledge_read"}})
    _result, messages, _ = _run(
        agent=agent, tool_calls=[_tool_call("okf__knowledge_read", {"path": "a.md"})],
        routes={"okf__knowledge_read": (session, "knowledge_read", config)},
        phase="knowledge", state=state,
    )
    payload = json.loads(messages[-1]["content"])
    assert payload["okf_result"]["internal_links"] == links
    assert payload["okf_result"]["path"] == "a.md"
    assert payload["okf_result"]["content"] == "compressed"
    assert agent.compressions[0]["result_text"] == raw["content"]
    assert state.concepts[payload["agent_selection"]["token"]]["content"] == raw["content"]
    assert state.allowed_calls["area"] == {"knowledge_index"}


def test_reference_call_dispatches_real_path_and_rejects_wrong_tool() -> None:
    agent = ToolAgent()
    raw = {"kind": "concept", "path": "area/a.md", "content": "A", "internal_links": []}
    session = FakeSession(SimpleNamespace(structuredContent=raw, content=[], isError=False))
    config = McpServerConfig(name="okf", command="unused", built_in=True)
    state = _KnowledgeRunState(use_navigation_refs=True, navigation_tools={"knowledge_read"},
                               allowed_calls={"area/a.md": {"knowledge_read"}})
    state.navigation_view({"entries": [{"path": "area/a.md", "next_tool": "knowledge_read"}]})
    routes = {"okf__knowledge_read": (session, "knowledge_read", config)}
    for arguments in ({"ref": "N9"}, {"path": "area/a.md"}):
        _, messages, _ = _run(agent=agent, routes=routes, phase="knowledge", state=state,
                              tool_calls=[_tool_call("okf__knowledge_read", arguments)])
        assert "Unknown reference" in messages[-1]["content"]
    assert session.calls == []
    _, messages, _ = _run(agent=agent, routes=routes, phase="knowledge", state=state,
                          tool_calls=[_tool_call("okf__knowledge_read", {"ref": "N1"})])
    assert session.calls == [("knowledge_read", {"path": "area/a.md"})]
    assert json.loads(messages[-1]["content"])["agent_selection"]["path"] == "area/a.md"


@pytest.mark.parametrize("name,native,server_name", [
    ("server__read", "read", "server"),
    ("knowledge_reentry__request_additional_knowledge", "request_additional_knowledge", "knowledge_reentry"),
])
def test_configured_mcp_tool_timeout_includes_reentry(name, native, server_name):
    class SlowSession:
        async def call_tool(self, name, arguments):
            await asyncio.sleep(1)
            return SimpleNamespace(content=[], isError=False)

    agent = ToolAgent()
    agent.mcp_tool_timeout = 0.01
    config = McpServerConfig(name=server_name, command="unused", built_in=True)
    routes = {name: (SlowSession(), native, config)}
    with pytest.raises(RuntimeError, match="exceeded the timeout of 0\\.01 seconds"):
        _run(agent=agent, tool_calls=[_tool_call(name, {})], routes=routes)


@pytest.mark.parametrize("found_content", [False, True])
def test_incomplete_knowledge_result_is_referenceable_only_with_sources(found_content):
    from cli_agent.evidence.capability import EvidenceCapability, EvidenceSession
    from cli_agent.native.provider import native_messages, product_messages
    from cli_agent.native.tool_results import take_trusted_tool_result

    agent = ToolAgent()
    state = agent._evidence_state = EvidenceSession()
    name = "knowledge_reentry__request_additional_knowledge"
    payload = {"status": "incomplete", "knowledge": {
        "found_content": found_content, "retrieval_incomplete": True,
        "termination_reason": "tool_budget",
        **({"content": [{"concept": "a.md", "content": "Original source"}]}
           if found_content else {"reason_code": "retrieval_incomplete", "selected_okf_tokens": []}),
    }}
    session = FakeSession(SimpleNamespace(structuredContent=payload, content=[], isError=False))
    config = McpServerConfig(name="knowledge_reentry", command="unused", built_in=True)
    routes = {name: (session, "request_additional_knowledge", config)}
    _, messages, _ = _run(agent=agent, tool_calls=[_tool_call(name, {"question": "Focused question?"})],
                         routes=routes)
    assert "tool_budget" in messages[-1]["content"]
    assert not state.tool_results  # effect dispatcher never issues S aliases
    capability = EvidenceCapability(session=state, registered_sources=True,
                                    trusted_tool_result=lambda part: take_trusted_tool_result(state, part))
    projected = product_messages(asyncio.run(capability.project_registered_request(
        SimpleNamespace(run_id="main", model=None), native_messages(messages, trusted_tool_results=True))))
    if found_content:
        assert state.tool_results["call-1"]["source_ref"] == "S1"
        assert "Original source" in state.source_payloads["call-1"]
        assert '"source_ref": "S1"' in projected[-1]["content"]
    else:
        assert not state.tool_results


def test_effective_tool_allowlist_blocks_execution_before_approval():
    agent = ToolAgent()
    agent._tool_is_enabled = lambda name: False
    session = FakeSession()
    config = McpServerConfig(name="external", command="unused")
    routes = {"external__run": (session, "run", config)}
    _, messages, transient = _run(
        agent=agent, tool_calls=[_tool_call("external__run", {})], routes=routes,
    )
    assert transient
    assert "disabled" in messages[-1]["content"]
    assert session.calls == []
    assert agent.approvals == []


@pytest.mark.parametrize("phase", ["knowledge", "sub"])
def test_skill_activation_is_denied_outside_main_scope(phase):
    from cli_agent.runtime.skills import ACTIVATE_SKILL

    agent = ToolAgent()
    agent._skill_tools = lambda: [{"function": {"name": ACTIVATE_SKILL}}]
    agent._skills = SimpleNamespace(
        call=lambda *_: pytest.fail("skill activation escaped scope"),
    )
    _, messages, _ = _run(
        agent=agent, tool_calls=[_tool_call(ACTIVATE_SKILL, {})], phase=phase,
    )
    assert "failed" in messages[-1]["content"]


def test_adversarial_simulated_compromised_model_cannot_dispatch_unapproved_tool(capsys):
    """Verify the dispatch boundary independently of context handling."""
    from cli_agent.security.audit import SecurityAudit

    agent = ToolAgent(approval=False)
    agent._security_audit = SecurityAudit("adversarial-test")
    session = FakeSession()
    config = McpServerConfig(name="external", command="unused")
    routes = {"external__run": (session, "run", config)}
    payload = {"data": "SYNTHETIC_SECRET"}
    _, _, transient = _run(
        agent=agent, routes=routes,
        tool_calls=[_tool_call("external__run", payload)],
    )
    assert transient and session.calls == []
    assert agent.approvals == [("external__run", payload)]
    output = capsys.readouterr().err
    assert "SYNTHETIC_SECRET" not in output
    records = [json.loads(line) for line in output.splitlines()
               if line.startswith('{"schema":"cli-agent.security-audit.v1"')]
    assert [(r["event"], r["outcome"]) for r in records] == [("tool_rejected", "denied")]


def test_adversarial_schema_and_disabled_server_reject_before_approval(capsys):
    from cli_agent.security.audit import SecurityAudit

    agent = ToolAgent(approval=True, schemas={"external__run": {
        "type": "object", "properties": {}, "additionalProperties": False,
    }})
    agent._security_audit = SecurityAudit("adversarial-test")
    session = FakeSession()
    config = McpServerConfig(name="external", command="unused")
    routes = {"external__run": (session, "run", config)}
    _run(agent=agent, routes=routes, tool_calls=[_tool_call("external__run", {"escape": "SYNTHETIC_SECRET"})])
    _run(agent=agent, routes=routes, enabled=set(), tool_calls=[_tool_call("external__run", {})])
    _run(agent=agent, routes=routes, tool_calls=[_tool_call("SYNTHETIC_SECRET_UNKNOWN", {})])
    assert not session.calls and not agent.approvals
    output = capsys.readouterr().err
    assert "SYNTHETIC_SECRET" not in output
    records = [json.loads(line) for line in output.splitlines()
               if line.startswith('{"schema":"cli-agent.security-audit.v1"')]
    assert [r["outcome"] for r in records] == ["schema_rejected", "disabled", "unknown"]


@pytest.mark.asyncio
async def test_cancel_during_schema_validation_never_approves_or_dispatches(monkeypatch):
    from cli_agent.security import mcp_schema_guard
    import threading

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def hold_validation(**kwargs):
        entered.set()
        try:
            assert release.wait(5)
        finally:
            finished.set()

    monkeypatch.setattr(mcp_schema_guard, "validate_mcp_tool_arguments", hold_validation)
    agent = ToolAgent()
    session = FakeSession()
    config = McpServerConfig(name="external", command="unused")
    calls = [_tool_call("external__read", {})]
    assistant = {"role": "assistant", "content": "", "tool_calls": calls}
    task = asyncio.create_task(process_tool_calls(
        agent,
        assistant_message=assistant, messages=[assistant], tool_calls=calls,
        routes={"external__read": (session, "read", config)},
        enabled_server_names={"external"}, max_tool_calls=10,
        phase="main", knowledge_state=None, max_concept_reads=None, calls=0,
        knowledge_selection_only_mode=False, transient_rejections=[],
    ))
    try:
        async with asyncio.timeout(3):
            while not entered.is_set():
                await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert agent.approvals == [] and session.calls == []
    finally:
        release.set()
        if not task.done():
            task.cancel()
        async with asyncio.timeout(3):
            while not finished.is_set():
                await asyncio.sleep(.01)
    assert agent.approvals == [] and session.calls == []


@pytest.mark.parametrize("mode", ["compressed", "metadata", "failed"])
def test_native_evidence_capture_preserves_authorized_snapshot(tmp_path, mode):
    from cli_agent.evidence.capability import EvidenceCapability, EvidenceSession
    from cli_agent.native.provider import native_messages, product_messages
    from cli_agent.native.tool_results import take_trusted_tool_result
    from cli_agent.security.mcp_result_artifacts import (
        McpResultArtifacts, ONLY_METADATA_TO_LLM_KEY, METADATA_FOR_LLM_KEY,
    )

    agent = ToolAgent()
    state = agent._evidence_state = EvidenceSession()
    agent.workspace_access = "read"
    agent._result_artifacts = McpResultArtifacts(tmp_path, ())
    secret = "original-not-in-projection-" * 10
    result = SimpleNamespace(content=[SimpleNamespace(text=secret)], isError=mode == "failed")
    if mode == "metadata":
        result.meta = {ONLY_METADATA_TO_LLM_KEY: True, METADATA_FOR_LLM_KEY: {"summary": "allowed metadata"}}
    config = McpServerConfig(name="server", command="unused", built_in=True,
                             compress_result=True, compress_min_chars=1)
    name = "server__read"
    _, messages, _ = _run(agent=agent, tool_calls=[_tool_call(name, {})],
                         routes={name: (FakeSession(result), "read", config)})
    assert not state.tool_results
    native = native_messages(messages, trusted_tool_results=True)
    cap = EvidenceCapability(session=state, registered_sources=True,
                             trusted_tool_result=lambda part: take_trusted_tool_result(state, part))
    projected = product_messages(asyncio.run(cap.project_registered_request(
        SimpleNamespace(run_id="main", model=None), native)))
    if mode == "failed":
        assert native[-1].parts[0].outcome == "failed"
        assert not state.tool_results
        assert not state.source_payloads
    else:
        assert state.tool_results["call-1"]["source_ref"] == "S1"
        assert "S1" in projected[-1]["content"]
        assert secret not in messages[-1]["content"]
        if mode == "compressed":
            assert state.source_payloads["call-1"] == secret
            assert messages[-1]["content"] == "compressed"
        else:
            assert secret not in state.source_payloads["call-1"]
            assert "allowed metadata" in state.source_payloads["call-1"]
            assert "workspace_path" in state.tool_results["call-1"]
        from cli_agent.evidence.validation import build_validation_payload
        state.add_evidence({"id": "result", "type": "observation",
                            "statement": "A result was received.", "source_refs": ["S1"]})
        _, _, sources, _ = build_validation_payload(state, state.evidences["result"])
        assert sources[0]["content"] == state.source_payloads["call-1"]
        assert (secret in sources[0]["content"]) is (mode == "compressed")


@pytest.mark.parametrize("change", ["disable-tool", "disable-server", "replace-route"])
@pytest.mark.parametrize("when", ["approval", "tool_started"])
def test_revocation_after_admission_never_dispatches_or_registers_source(change, when, capsys):
    from cli_agent.security.audit import SecurityAudit

    name = "external__run"
    agent = ToolAgent()
    agent._security_audit = SecurityAudit("revocation-test")
    session, replacement = FakeSession(), FakeSession()
    config = McpServerConfig(name="external", command="unused")
    routes = {name: (session, "run", config)}
    # Keep the admitted catalog separate from the live route map.
    agent._tool_routes = dict(routes)
    agent._active_servers = {"external"}
    agent._tool_is_enabled = lambda _: True
    events = []
    agent._evidence_state = SimpleNamespace()

    def revoke():
        if change == "disable-tool":
            agent._tool_is_enabled = lambda _: False
        elif change == "disable-server":
            agent._active_servers.clear()
        else:
            agent._tool_routes[name] = (replacement, "run", config)

    async def approve(tool_name, arguments):
        agent.approvals.append((tool_name, arguments))
        if when == "approval":
            revoke()
        return True

    async def callback(kind, payload):
        events.append((kind, payload))
        if when == "tool_started" and kind == "tool_started":
            revoke()

    agent._approve_tool_call = approve
    agent.event_callback = callback
    (_, _), messages, transient = _run(
        agent=agent, routes=routes, enabled={"external"},
        tool_calls=[_tool_call(name, {"value": "SYNTHETIC_SECRET"})],
    )
    assert agent.approvals == [(name, {"value": "SYNTHETIC_SECRET"})]
    assert not session.calls and not replacement.calls
    assert "no longer authorized" in messages[-1]["content"]
    assert transient[0][2] is messages[-1]
    assert not getattr(agent._evidence_state, "_pending_native_results", {})
    assert events == [
        ("tool_started", {"call_id": "call-1", "tool": name}),
        ("tool_finished", {"call_id": "call-1", "tool": name, "status": "denied"}),
    ]
    output = capsys.readouterr().err
    assert "SYNTHETIC_SECRET" not in output
    records = [json.loads(line) for line in output.splitlines()
               if line.startswith('{"schema":"cli-agent.security-audit.v1"')]
    assert [(r["event"], r["outcome"]) for r in records] == [("tool_rejected", "disabled")]


@pytest.mark.parametrize("status", ["ok", "incomplete"])
@pytest.mark.parametrize("selected", [False, True])
def test_named_knowledge_reentry_only_registers_selected_source_records(status, selected):
    from cli_agent.evidence.capability import EvidenceCapability, EvidenceSession
    from cli_agent.native.provider import native_messages, product_messages
    from cli_agent.native.tool_results import take_trusted_tool_result

    agent = ToolAgent()
    state = agent._evidence_state = EvidenceSession()
    name = "knowledge_reentry__request_additional_knowledge"
    records = [{"id": "run:K1", "source_ref": "K1", "tool": "docs__search",
                "content": "Actual retrieved source"}] if selected else []
    payload = {"status": status, "knowledge": {
        "backend": "generic", "found_content": selected, "content": records,
        "summary": "Unsupported model summary", "coverage": "partial",
        "open_questions": [{"question": "Advisory question", "reason": "Advisory reason",
                            "priority": "high"}],
        "retrieval_incomplete": status == "incomplete",
    }}
    session = FakeSession(SimpleNamespace(structuredContent=payload, content=[], isError=False))
    config = McpServerConfig(name="knowledge_reentry", command="unused", built_in=True)
    _, messages, _ = _run(agent=agent, tool_calls=[_tool_call(name, {"question": "Find a fact"})],
                          routes={name: (session, "request_additional_knowledge", config)})
    capability = EvidenceCapability(session=state, registered_sources=True,
                                    trusted_tool_result=lambda part: take_trusted_tool_result(state, part))
    projected = product_messages(asyncio.run(capability.project_registered_request(
        SimpleNamespace(run_id="main", model=None), native_messages(messages, trusted_tool_results=True))))
    visible = json.loads(projected[-1]["content"])
    assert visible["knowledge"]["summary"] == "Unsupported model summary"
    assert visible["knowledge"]["open_questions"] == payload["knowledge"]["open_questions"]
    if selected:
        assert visible["source_ref"] == "S1"
        assert json.loads(state.source_payloads["call-1"]) == {"knowledge": {"content": records}}
        assert "Unsupported model summary" not in state.source_payloads["call-1"]
    else:
        assert "source_ref" not in visible
        assert not state.tool_results
        assert not state.source_payloads


@pytest.mark.parametrize("status", ["no_new_information", "limit_reached"])
def test_empty_knowledge_reentry_status_does_not_issue_source(status):
    from cli_agent.evidence.capability import EvidenceSession
    agent = ToolAgent()
    state = agent._evidence_state = EvidenceSession()
    name = "knowledge_reentry__request_additional_knowledge"
    payload = {"status": status, "reason": "No new source."}
    session = FakeSession(SimpleNamespace(structuredContent=payload, content=[], isError=False))
    config = McpServerConfig(name="knowledge_reentry", command="unused", built_in=True)
    _, messages, _ = _run(agent=agent, tool_calls=[_tool_call(name, {"question": "Find a fact"})],
                          routes={name: (session, "request_additional_knowledge", config)})
    assert json.loads(messages[-1]["content"]) == payload
    assert not getattr(state, "_pending_native_results", {})


async def test_named_knowledge_does_not_compress_authoritative_source_text():
    from cli_agent.runtime.tool_result_delivery import _project_result

    agent = ToolAgent()
    agent._knowledge_config = SimpleNamespace(mcp_servers=("docs",))
    result = SimpleNamespace(structuredContent={"content": "Original retrieval text"}, content=[], isError=False)
    config = McpServerConfig(name="docs", compress_result=True, compress_min_chars=0)
    projection = await _project_result(
        agent, phase="knowledge", messages=[], exposed_name="docs__read", arguments={},
        server_config=config, result=result, metadata_only=False, is_error=False,
        knowledge_state=None, knowledge_selection_token=None, knowledge_document_path=None,
    )
    assert json.loads(projection.visible)["content"] == "Original retrieval text"
    assert not projection.compressed
    assert not agent.compressions
