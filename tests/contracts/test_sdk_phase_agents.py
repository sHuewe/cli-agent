"""End-to-end configured phase substitution through SDK ask()."""
from pydantic_ai import Agent
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from cli_agent.sdk.phases import PlanningOutput, PlanningDependencies, MainDependencies


async def test_native_planning_main_handoff_and_no_persistent_plan(contract):
    contract.project(agent_options='planning_enabled = true')
    count = 0
    def plan(messages, info):
        nonlocal count
        count += 1
        assert 'current task' in str(messages)
        assert 'write_file' not in {t.name for t in info.function_tools}
        p = {'goal': 'test plan', 'steps': [{'id': 'step_1', 'status': 'pending', 'description': 'unique plan step'}]} if count == 1 else None
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {'plan': p})])
    def main(messages, info):
        assert 'current task' in str(messages)
        if count == 1:
            assert 'unique plan step' in str(messages)
        else:
            assert 'previous answer' in str(messages)
        return ModelResponse(parts=[TextPart('previous answer')])
    builder = contract.builder().with_planning_agent(Agent(FunctionModel(plan), output_type=PlanningOutput, deps_type=PlanningDependencies))
    builder.with_main_agent(Agent(FunctionModel(main), deps_type=MainDependencies))
    async with builder.build() as sdk:
        assert (await sdk.ask('current task')).answer == 'previous answer'
        assert (await sdk.get_state()).history_length == 2
        assert (await sdk.ask('current task again')).answer == 'previous answer'
        assert (await sdk.get_state()).history_length == 4
    assert count == 2


async def test_custom_main_product_tools_still_require_approval(contract):
    target = contract.workspace / 'phase.txt'
    calls = 0
    approvals = []
    async def approve(name, args):
        approvals.append(name)
        return False
    def main(messages, info):
        nonlocal calls
        calls += 1
        if calls == 1:
            assert 'write_file' in {t.name for t in info.function_tools}
            return ModelResponse(parts=[ToolCallPart('write_file', {'path': 'phase.txt', 'content': 'no'}, tool_call_id='write1')])
        assert not target.exists()
        return ModelResponse(parts=[TextPart('denied')])
    async with contract.builder(workspace_access='write').with_approval_callback(approve).with_main_agent(Agent(FunctionModel(main))).build() as sdk:
        assert (await sdk.ask('Write only if approved')).answer == 'denied'
    assert approvals == ['write_file']
    assert not target.exists()


async def test_configured_native_agent_uses_real_provider_and_schema(contract):
    from .harness import call, calls, contains, offered
    from cli_agent.sdk.phases import PlanningOutput
    def reply(request):
        assert contains(request, 'native standalone text')
        output = next(name for name in offered(request) if name.startswith('final_result'))
        return calls(call(output, {'plan': None}))
    contract.provider.script(reply)
    planning = contract.builder().build().get_planning_agent()
    result = await planning.run('native standalone text', deps=PlanningDependencies())
    assert result.output == PlanningOutput(plan=None)
    assert isinstance(result.output, PlanningOutput)


async def test_custom_knowledge_uses_host_read_and_source_selection(contract):
    import re
    from .test_knowledge_and_delegation import setup_repository, FACT, SECRET, READ
    from .harness import contains
    from cli_agent.sdk.phases import KnowledgeDependencies, KnowledgeOutput
    setup_repository(contract)
    count = 0
    def knowledge(messages, info):
        nonlocal count
        count += 1
        from pydantic_ai.messages import ModelRequest, UserPromptPart, ToolReturnPart
        text = '\n'.join(str(part.content) for message in messages if isinstance(message, ModelRequest)
                         for part in message.parts if isinstance(part, (UserPromptPart, ToolReturnPart)))
        assert SECRET not in text
        if count == 1:
            assert READ in {t.name for t in info.function_tools}
            ref = re.search(r'"ref"\s*:\s*"(N[0-9]+)"', text)
            assert ref
            return ModelResponse(parts=[ToolCallPart(READ, {'ref': ref.group(1)}, tool_call_id='read1')])
        assert FACT in text
        token = re.search(r'OKFSEL-[A-Za-z0-9_-]+', text)
        assert token
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            'found_content': True, 'selected_okf_tokens': [token.group()], 'reason_code': 'selected',
        })])
    def main(req):
        assert contains(req, FACT)
        assert not contains(req, SECRET)
        return 'grounded'
    contract.provider.script(main)
    external = Agent(FunctionModel(knowledge), output_type=KnowledgeOutput, deps_type=KnowledgeDependencies)
    async with contract.builder().with_knowledge_agent(external).build() as sdk:
        assert (await sdk.ask('Find the contract concept')).answer == 'grounded'
    assert count == 2
