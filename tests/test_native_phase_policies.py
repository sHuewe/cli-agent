"""Phase-local policy must not leak into another native agent's scope."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.tools import ToolDefinition

from cli_agent.native.conversation_phase import MainPhase, SubPhase
from cli_agent.native.generic_knowledge_phase import GenericKnowledgePhase
from cli_agent.runtime.generic_knowledge import SourceRegistry
from cli_agent.native.runtime import create_product_phase
from cli_agent.runtime.product_phase import PhaseRunState


def phase(name, agent, *, knowledge=None, tools=()):
    return create_product_phase(
        agent, phase=name, messages=[{"role": "system", "content": "base"}],
        tools=list(tools), routes={}, enabled_server_names=None,
        max_tool_calls=10, knowledge_state=knowledge,
        state=PhaseRunState(),
    )


def test_only_conversation_phases_use_the_request_budget_and_evidence():
    agent = SimpleNamespace(
        _request_tool_limit=20, _request_tool_calls=20,
        _flow_output_contract=object(), _evidence_state=object(),
    )
    tool = {"function": {"name": "read", "parameters": {"type": "object"}}}
    knowledge = SourceRegistry(10000)
    main = phase("main", agent, tools=[tool])
    sub = phase("sub", agent, tools=[tool])
    retrieval = phase("knowledge", agent, knowledge=knowledge, tools=[tool])

    for runner, cls in [(main, MainPhase), (sub, SubPhase), (retrieval, GenericKnowledgePhase)]:
        assert isinstance(runner, cls)
        runner.enable_native_evidence()
    assert main.get_tools() == sub.get_tools() == []
    assert retrieval.get_tools() == []
    assert main.native_evidence_names == sub.native_evidence_names
    assert main.native_evidence_names
    assert not retrieval.native_evidence_names
    assert main.flow_contract() is agent._flow_output_contract
    assert sub.flow_contract() is retrieval.flow_contract() is None
    with pytest.raises(ValueError, match="Unknown product phase"):
        phase("unknown", agent)


@pytest.mark.asyncio
async def test_main_prepares_once_before_projection_and_records_effective_catalog(monkeypatch):
    agent = SimpleNamespace(
        _run_pause_checkpoint=AsyncMock(),
        _skill_prompt_section=lambda **_: "active skills",
    )
    main = phase("main", agent)
    skill_section = AsyncMock(return_value="skills")
    monkeypatch.setattr(main, "skill_section", skill_section)
    tools = [ToolDefinition(name="read")]
    tools, projected = await main.prepare_request(tools, None)
    assert main.messages[0]["content"] == "base\n\nskills"
    # The evidence bridge passes already prepared, projected messages.
    await main.prepare_request(tools, projected)
    assert agent._run_pause_checkpoint.await_count == 1
    assert skill_section.await_count == 1
    assert [t["function"]["name"] for t in agent._last_working_tools] == ["read"]
    await main.prepare_request(tools, None)
    assert main.messages[0]["content"] == "base\n\nskills"
    assert agent._run_pause_checkpoint.await_count == 2


def test_knowledge_budget_restricts_prepared_native_catalog():
    knowledge = SourceRegistry(100)
    agent = SimpleNamespace()
    retrieval = phase("knowledge", agent, knowledge=knowledge)
    retrieval.state.tool_calls = retrieval.max_tool_calls
    assert retrieval.get_tools() == []
    assert knowledge.limited


def _tool(name, description="A useful tool"):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {"secret_schema_field": {"type": "string"}}},
    }}


def _names(runner):
    return {t["function"]["name"] for t in runner.get_tools()}


@pytest.mark.asyncio
async def test_deferring_is_request_local_and_does_not_expand_authority():
    from cli_agent.native.tool_deferring import ACTIVATE_TOOLS
    from cli_agent.native.provider import native_tool_definition

    disabled = {"disabled"}
    agent = SimpleNamespace(
        main_tool_deferring=True, main_always_visible_tools=("read", "disabled"),
        sub_run_tool_deferring=True, sub_run_always_visible_tools=(),
        _tool_is_enabled=lambda name: name not in disabled,
    )
    tools = [_tool("read"), _tool("lookup", "A lookup " + "x" * 1000), _tool("disabled")]
    main = phase("main", agent, tools=tools)
    worker = phase("sub", agent, tools=tools)
    # Caller-supplied SDK phase agents retain the original catalogue.
    assert "lookup" in _names(main)
    main.prepare_managed_graph()
    worker.prepare_managed_graph()
    assert _names(main) == {"read", ACTIVATE_TOOLS}
    assert _names(worker) == {ACTIVATE_TOOLS}

    definitions = [native_tool_definition(t, require_schema=False) for t in main.get_tools()]
    _, projected = await main.prepare_request(definitions, None)
    prompt = projected[0].parts[0].content
    assert "lookup" in prompt and "A lookup" in prompt
    assert "secret_schema_field" not in prompt
    assert "disabled" not in prompt
    assert "x" * 181 not in prompt
    assert main.messages[0]["content"] == "base"
    initial = agent._last_working_tool_discovery
    assert initial["direct"] == [ACTIVATE_TOOLS, "read"]
    assert initial["activated"] == []
    assert [row["name"] for row in initial["deferred"]] == ["lookup"]
    assert len(initial["deferred"][0]["description"]) == 180

    activate = main.internal_tool_handlers()[ACTIVATE_TOOLS]
    assert (await activate(agent, {"names": ["lookup", "disabled"]}, [], "bad"))[0] == "error"
    assert _names(main) == {"read", ACTIVATE_TOOLS}
    assert (await activate(agent, {"names": ["lookup"]}, [], "valid"))[0] == "success"
    assert _names(main) == {"read", "lookup", ACTIVATE_TOOLS}
    assert _names(worker) == {ACTIVATE_TOOLS}
    definitions = [native_tool_definition(t, require_schema=False) for t in main.get_tools()]
    await main.prepare_request(definitions, None)
    latest = agent._last_working_tool_discovery
    assert latest == {"direct": [ACTIVATE_TOOLS, "read"], "activated": ["lookup"], "deferred": []}
    assert initial["activated"] == []  # old snapshots cannot mutate

    agent._sub_runs = [{"messages": worker.messages, "tools": []}]
    definitions = [native_tool_definition(t, require_schema=False) for t in worker.get_tools()]
    await worker.prepare_request(definitions, None)
    assert agent._sub_runs[0]["tool_discovery"]["direct"] == [ACTIVATE_TOOLS]
    assert agent._sub_runs[0]["tool_discovery"]["activated"] == []
    assert {row["name"] for row in agent._sub_runs[0]["tool_discovery"]["deferred"]} == {"read", "lookup"}
    assert agent._last_working_tool_discovery is latest

    disabled.add("lookup")
    assert _names(main) == {"read", ACTIVATE_TOOLS}
    assert _names(worker) == {ACTIVATE_TOOLS}


def test_deferring_does_not_add_tools_to_explicit_flow_allowlist_or_budget():
    from cli_agent.evidence.capability import ADD_EVIDENCE_TOOL_NAME
    from cli_agent.state.sub_runs import SUB_RUN_SOFT_TOOL_LIMIT

    agent = SimpleNamespace(main_tool_deferring=True, sub_run_tool_deferring=True,
                            _flow_tool_allowlist={"read"})
    main = phase("main", agent, tools=[_tool("read"), _tool("denied")])
    main.prepare_managed_graph()
    assert _names(main) == {"read"}

    agent._flow_tool_allowlist = None
    agent._request_tool_limit = 5
    agent._request_tool_calls = 5
    main = phase("main", agent, tools=[_tool("read")])
    main.prepare_managed_graph()
    assert not _names(main)

    agent._request_tool_calls = 0
    worker = phase("sub", agent, tools=[_tool("read"), _tool(ADD_EVIDENCE_TOOL_NAME)])
    worker.prepare_managed_graph()
    worker.state.tool_calls = SUB_RUN_SOFT_TOOL_LIMIT
    assert _names(worker) == {ADD_EVIDENCE_TOOL_NAME}
