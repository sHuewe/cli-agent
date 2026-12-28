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
