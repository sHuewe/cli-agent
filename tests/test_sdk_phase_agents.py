"""Native phase SDK contracts and the explicit trusted extension path."""
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel as NativeTestModel

from cli_agent.native.phase_agents import run_replacement
from cli_agent.sdk import AgentBuilder
from cli_agent.sdk.phases import (
    PlanningOutput, PlanningDependencies, KnowledgeOutput, KnowledgeDependencies,
    MainDependencies, EvidenceValidationOutput, SubAgentOutput,
)


def test_getters_and_builder_snapshot():
    builder = AgentBuilder().with_project_config(vision={'enabled': True})
    sdk = builder.build()
    for phase in ('planning', 'knowledge', 'main', 'image_extraction', 'evidence_validation', 'sub'):
        native = getattr(sdk, f'get_{phase}_agent')(detached=True)
        assert type(native) is Agent
        assert getattr(sdk, f'get_{phase}_agent')(detached=True) is not native
        getattr(builder, f'with_{phase}_agent')(native)
        assert getattr(builder.build(), f'get_{phase}_agent')(detached=True) is native
    assert sdk.get_planning_agent(detached=True).output_type is PlanningOutput
    with pytest.raises(TypeError):
        builder.with_planning_agent(Agent(NativeTestModel()))
    assert sdk.get_planning_agent(detached=True) is not builder.build().get_planning_agent()


def test_invalid_contracts():
    with pytest.raises(ValidationError):
        PlanningOutput.model_validate({'plan': {'goal': 'goal', 'steps': [
            {'id': 'a', 'description': 'A', 'status': 'completed'}]}})
    with pytest.raises(ValidationError):
        KnowledgeOutput(source_refs=[], coverage="complete")
    with pytest.raises(ValidationError):
        EvidenceValidationOutput(status='supported', reason=' ')
    with pytest.raises(ValidationError):
        SubAgentOutput(status='completed', summary='', evidence_ids=[], confidence='high', uncertainties=[])


async def test_detached_agent_native_prompt_and_typed_output():
    sdk = AgentBuilder().build()
    planning = sdk.get_planning_agent(detached=True)
    def respond(messages, info):
        assert 'A real prompt' in str(messages)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {'plan': None})])
    result = await planning.run('A real prompt', model=FunctionModel(respond), deps=PlanningDependencies())
    assert result.output == PlanningOutput(plan=None)


async def test_detached_knowledge_output_validator_retries_in_graph():
    sdk = AgentBuilder().build()
    knowledge = sdk.get_knowledge_agent(detached=True)
    responses = iter(['invented', 'valid'])
    def respond(messages, info):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            'source_refs': [next(responses)],
        })])
    result = await knowledge.run('research', model=FunctionModel(respond), deps=KnowledgeDependencies({'valid'}))
    assert result.output.source_refs == ['valid']
    assert result.usage.requests == 2


async def test_foreign_agent_receives_actual_history():
    def respond(messages, info):
        assert 'prior dialogue' in str(messages)
        assert 'plan handoff' in str(messages)
        assert 'current task' in str(messages)
        return ModelResponse(parts=[TextPart('custom answer')])
    main = Agent(FunctionModel(respond), deps_type=MainDependencies)
    owner = SimpleNamespace(_sdk_phase_agents={'main': main})
    assert await run_replacement(owner, 'main', [
        {'role': 'user', 'content': 'prior dialogue'},
        {'role': 'assistant', 'content': 'prior answer'},
        {'role': 'user', 'content': 'plan handoff'},
        {'role': 'user', 'content': 'current task'},
    ]) == 'custom answer'


def test_session_bound_phase_definitions_are_native_but_not_managed_overrides():
    builder = AgentBuilder().with_project_config(vision={'enabled': True})
    sdk = builder.build()
    from cli_agent.sdk.session_phases import SessionPhaseToolset
    for phase in ('planning', 'knowledge', 'main', 'sub', 'image_extraction', 'evidence_validation'):
        native = getattr(sdk, f'get_{phase}_agent')()
        assert type(native) is Agent
        tool_bearing = phase in ('planning', 'knowledge', 'main', 'sub')
        assert any(isinstance(t, SessionPhaseToolset) for t in native.toolsets) == tool_bearing
        if tool_bearing:
            with pytest.raises(TypeError, match='Session-bound'):
                getattr(builder, f'with_{phase}_agent')(native)


async def test_phase_lease_rejects_unstarted_worker():
    from cli_agent.sdk.session_phases import PhaseLease

    lease = PhaseLease("main", "test")
    with pytest.raises(RuntimeError, match="worker has not been started"):
        await lease.wait(lease.ready)
    with pytest.raises(RuntimeError, match="worker has not been started"):
        await lease.call("tools")
    assert lease.commands.empty()
    assert not lease.ready.done()


def test_planning_contract_advertises_descriptions_but_returns_normalized_plan():
    schema = PlanningOutput.model_json_schema()
    plan_schema = schema["$defs"]["Plan"]
    assert plan_schema["properties"]["steps"]["items"]["type"] == "string"
    assert "PlanStep" not in schema["$defs"]
    output = PlanningOutput.model_validate({"plan": {"goal": "Scope", "steps": ["One", "Two"]}})
    assert [step.id for step in output.plan.steps] == ["step_1", "step_2"]
    assert all(step.status == "pending" for step in output.plan.steps)
    assert PlanningOutput.model_validate_json(output.model_dump_json()) == output
