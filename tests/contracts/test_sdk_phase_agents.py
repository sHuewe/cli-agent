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
        assert 'os__write_file' not in {t.name for t in info.function_tools}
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
            assert 'os__write_file' in {t.name for t in info.function_tools}
            return ModelResponse(parts=[ToolCallPart('os__write_file', {'path': 'phase.txt', 'content': 'no'}, tool_call_id='write1')])
        assert not target.exists()
        return ModelResponse(parts=[TextPart('denied')])
    async with contract.builder(workspace_access='write').with_approval_callback(approve).with_main_agent(Agent(FunctionModel(main))).build() as sdk:
        assert (await sdk.ask('Write only if approved')).answer == 'denied'
    assert approvals == ['os__write_file']
    assert not target.exists()


async def test_configured_native_agent_uses_real_provider_and_schema(contract):
    from .harness import call, calls, contains, offered
    from cli_agent.sdk.phases import PlanningOutput
    def reply(request):
        assert contains(request, 'native standalone text')
        output = next(name for name in offered(request) if name.startswith('final_result'))
        return calls(call(output, {'plan': None}))
    contract.provider.script(reply)
    planning = contract.builder().build().get_planning_agent(detached=True)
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
            return ModelResponse(parts=[ToolCallPart(READ, {'path': 'concept.md'}, tool_call_id='read1')])
        assert FACT in text
        token = re.search(r'\bK1\b', text)
        assert token
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            'source_refs': ['K99'] if count == 2 else [token.group()],
            'summary': 'Advisory assessment',
        })])
    def main(req):
        assert contains(req, FACT)
        assert not contains(req, SECRET)
        return 'grounded'
    contract.provider.script(main)
    external = Agent(FunctionModel(knowledge), output_type=KnowledgeOutput, deps_type=KnowledgeDependencies)
    async with contract.builder().with_knowledge_agent(external).build() as sdk:
        assert (await sdk.ask('Find the contract concept')).answer == 'grounded'
    assert count == 3


async def test_exported_main_agent_has_constructor_tools_and_uses_worker(contract):
    from cli_agent.sdk.session_phases import SessionPhaseToolset
    target = contract.workspace / 'phase.txt'
    approvals = []
    calls = 0

    async def approve(name, args):
        approvals.append(name)
        return False

    def model(messages, info):
        nonlocal calls
        calls += 1
        if calls == 1:
            assert 'os__write_file' in {t.name for t in info.function_tools}
            return ModelResponse(parts=[ToolCallPart('os__write_file', {'path': 'phase.txt', 'content': 'no'}, tool_call_id='write1')])
        assert not target.exists()
        return ModelResponse(parts=[TextPart('denied')])

    sdk = contract.builder(workspace_access='write').with_approval_callback(approve).build()
    native = sdk.get_main_agent()
    assert type(native) is Agent
    assert any(isinstance(t, SessionPhaseToolset) for t in native.toolsets)
    async with sdk:
        result = await native.run('Write only if approved', model=FunctionModel(model))
        assert result.output == 'denied'
        assert (await sdk.get_state()).history_length == 0
    assert approvals == ['os__write_file']
    assert not target.exists()


async def test_exported_knowledge_runs_actual_okf_read(contract):
    import re
    from .test_knowledge_and_delegation import setup_repository, FACT, SECRET, READ
    from cli_agent.sdk.phases import KnowledgeDependencies, KnowledgeOutput
    setup_repository(contract)
    calls = 0

    def model(messages, info):
        nonlocal calls
        calls += 1
        from pydantic_ai.messages import ModelRequest, UserPromptPart, ToolReturnPart
        text = '\n'.join(str(part.content) for message in messages if isinstance(message, ModelRequest)
                         for part in message.parts if isinstance(part, (UserPromptPart, ToolReturnPart)))
        assert SECRET not in text
        if calls == 1:
            assert READ in {t.name for t in info.function_tools}
            return ModelResponse(parts=[ToolCallPart(READ, {'path': 'concept.md'}, tool_call_id='read1')])
        assert FACT in text
        token = re.search(r'\bK1\b', text)
        assert token
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            'source_refs': [token.group()],
        })])

    async with contract.builder().build() as sdk:
        native = sdk.get_knowledge_agent()
        deps = KnowledgeDependencies()
        result = await native.run('Find the contract concept', deps=deps, model=FunctionModel(model))
        assert isinstance(result.output, KnowledgeOutput)
        assert result.output.source_refs == ['K1']
        assert FACT in str(deps.retrieved)
        assert SECRET not in str(deps.retrieved)
        assert (await sdk.get_state()).history_length == 0
    assert calls == 2


async def test_exported_planning_agent_binds_read_only_tools(contract):
    from .test_knowledge_and_delegation import setup_repository, REENTRY
    setup_repository(contract)
    def model(messages, info):
        names = {t.name for t in info.function_tools}
        assert REENTRY in names
        assert 'os__write_file' not in names
        assert 'native standalone plan' in str(messages)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {'plan': None})])
    async with contract.builder(workspace_access='write').build() as sdk:
        planner = sdk.get_planning_agent()
        result = await planner.run('native standalone plan', model=FunctionModel(model))
        assert result.output == PlanningOutput(plan=None)


async def test_exported_main_agent_requires_live_session(contract):
    import pytest
    sdk = contract.builder().build()
    native = sdk.get_main_agent()
    model = FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart('hello')]))
    with pytest.raises(RuntimeError, match='nicht gestartet'):
        await native.run('hello', model=model)
    async with sdk:
        assert (await native.run('hello', model=model)).output == 'hello'
    with pytest.raises(RuntimeError, match='nicht gestartet'):
        await native.run('hello', model=model)


async def test_exported_native_agent_reuses_live_stdio_and_updates_catalog(contract):
    from .test_external_mcp import configure_probe, NAME
    from .harness import call, calls, contains, offered
    journal = configure_probe(contract)

    def invoke(request):
        assert NAME in offered(request)
        return calls(call(NAME, {'value': 'from-native'}))

    def finish(request):
        assert contains(request, 'external-result:from-native')
        return 'first result'

    def after_disable(request):
        assert NAME not in offered(request)
        return 'second result'

    contract.provider.script(invoke, finish, after_disable)
    async def approve(*_):
        return True

    async with contract.builder().with_approval_callback(approve).build() as sdk:
        native = sdk.get_main_agent()
        assert (await native.run('Invoke external MCP')).output == 'first result'
        assert (await sdk.get_state()).history_length == 0
        assert journal.read_text().splitlines() == ['started', 'from-native']
        await sdk.disable_server('probe')
        assert (await native.run('No external MCP')).output == 'second result'
    assert journal.read_text().splitlines() == ['started', 'from-native']


async def test_exported_sub_run_has_no_coordinator_tools(contract):
    from cli_agent.sdk.phases import SubAgentDependencies
    def model(messages, info):
        names = {t.name for t in info.function_tools}
        assert 'os__read_text_file' in names
        assert 'agent__start_sub_run' not in names
        assert 'agent__update_plan' not in names
        assert 'agent__create_plan' not in names
        assert 'agent__complete_plan_step' not in names
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            'status': 'partial', 'summary': 'no finding needed', 'evidence_ids': [],
            'confidence': 'low', 'uncertainties': [],
        })])
    async with contract.builder(workspace_access='read').build() as sdk:
        result = await sdk.get_sub_agent().run(
            'Inspect the selected item without further delegation', model=FunctionModel(model),
            deps=SubAgentDependencies(),
        )
        assert result.output.status == 'partial'
        assert (await sdk.get_state()).history_length == 0


async def test_native_phase_worker_serialization_and_cancellation(contract):
    import asyncio
    import pytest
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked(messages, info):
        entered.set()
        await release.wait()
        return ModelResponse(parts=[TextPart('done')])

    async with contract.builder().build() as sdk:
        native = sdk.get_main_agent()
        task = asyncio.create_task(native.run('external task', model=FunctionModel(blocked)))
        await asyncio.wait_for(entered.wait(), 5)
        queued = asyncio.create_task(sdk.get_state())
        await asyncio.sleep(0.05)
        assert not queued.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert (await asyncio.wait_for(queued, 5)).history_length == 0
        release.set()
        assert (await native.run('new task', model=FunctionModel(blocked))).output == 'done'


async def test_close_cancels_active_native_request(contract):
    import asyncio
    import pytest
    entered = asyncio.Event()

    async def blocked(messages, info):
        entered.set()
        await asyncio.Event().wait()

    sdk = contract.builder().build()
    await sdk.start()
    try:
        native = sdk.get_main_agent()
        task = asyncio.create_task(native.run('external task', model=FunctionModel(blocked)))
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.wait_for(sdk.close(), 5)
        with pytest.raises((asyncio.CancelledError, RuntimeError)):
            await asyncio.wait_for(task, 5)
    finally:
        await sdk.close()


async def test_exported_planning_can_call_managed_knowledge(contract):
    from .test_knowledge_and_delegation import setup_repository, REENTRY, FACT, read_concept, select_concept
    setup_repository(contract)
    contract.provider.script(read_concept, select_concept)
    calls = 0

    def model(messages, info):
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelResponse(parts=[ToolCallPart(REENTRY, {'question': 'Find the contract concept'}, tool_call_id='research1')])
        assert FACT in str(messages)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {'plan': None})])

    async with contract.builder().build() as sdk:
        assert (await sdk.get_planning_agent().run('Prepare the analysis', model=FunctionModel(model))).output == PlanningOutput(plan=None)
    assert calls == 2


async def test_exported_knowledge_rejects_caller_supplied_tokens(contract):
    from .test_knowledge_and_delegation import setup_repository
    from cli_agent.sdk.phases import KnowledgeDependencies
    setup_repository(contract)
    count = 0

    def model(messages, info):
        nonlocal count
        count += 1
        if count == 1:
            value = {'source_refs': ['forged']}
        else:
            value = {'source_refs': []}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, value)])

    async with contract.builder().build() as sdk:
        deps = KnowledgeDependencies({'forged'})
        result = await sdk.get_knowledge_agent().run('Unrelated question', deps=deps, model=FunctionModel(model))
        assert not result.output.source_refs
        assert not deps.known_source_refs
        assert not deps.retrieved["content"]
    assert count == 2


async def test_exported_run_preserves_sdk_dialogue_and_accepts_native_history(contract):
    from .harness import contains
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    def after(req):
        assert contains(req, 'original SDK task')
        assert not contains(req, 'native-specific task')
        return 'original SDK response again'
    contract.provider.script('original SDK response', after)

    def model(messages, info):
        assert 'native-specific task' in str(messages)
        assert 'plan from native caller' in str(messages)
        assert 'original SDK task' not in str(messages)
        return ModelResponse(parts=[TextPart('native answer')])

    async with contract.builder().build() as sdk:
        await sdk.ask('original SDK task')
        native = sdk.get_main_agent()
        result = await native.run('native-specific task', model=FunctionModel(model),
                                  message_history=[ModelRequest(parts=[UserPromptPart('plan from native caller')])])
        assert result.output == 'native answer'
        assert (await sdk.get_state()).history_length == 2
        await sdk.ask('another SDK task')
        assert (await sdk.get_state()).history_length == 4


async def _exercise_native_tool_evidence(contract, *, exported):
    from cli_agent.evidence.capability import EVIDENCE_TOOL_NAMES
    from pydantic_ai.messages import ModelRequest, ToolReturnPart
    from .test_external_mcp import configure_probe, NAME
    import re

    journal = configure_probe(contract)
    calls = 0

    async def approve(*_):
        return True

    def model(messages, info):
        nonlocal calls
        calls += 1
        returns = [p for m in messages if isinstance(m, ModelRequest)
                   for p in m.parts if isinstance(p, ToolReturnPart)]
        if calls == 1:
            assert NAME in {t.name for t in info.function_tools}
            assert EVIDENCE_TOOL_NAMES <= {t.name for t in info.function_tools}
            return ModelResponse(parts=[ToolCallPart(NAME, {"value": "verified"}, tool_call_id="read")])
        if calls == 2:
            result = next(p for p in returns if p.tool_call_id == "read")
            assert result.outcome == "success"
            assert "external-result:verified" in str(result.content)
            assert re.search(r'(?:Quelle S1:|"source_ref":\s*"S1")', str(result.content))
            assert result.metadata["evidence_source"]["result_id"] == "read"
            return ModelResponse(parts=[ToolCallPart("agent__add_evidence", {
                "id": "verified", "type": "observation",
                "statement": "External result is verified.", "source_refs": ["S1"],
            }, tool_call_id="evidence")])
        assert "External result is verified." in str(messages)
        return ModelResponse(parts=[TextPart("done")])

    builder = contract.builder().with_approval_callback(approve)
    if not exported:
        builder.with_main_agent(Agent(FunctionModel(model)))
    async with builder.build() as sdk:
        if exported:
            result = await sdk.get_main_agent().run("Use the external source", model=FunctionModel(model))
            assert result.output == "done"
        else:
            assert (await sdk.ask("Use the external source")).answer == "done"
    assert calls == 3
    assert journal.read_text().splitlines() == ["started", "verified"]


async def test_override_native_tool_return_captured_as_evidence(contract):
    await _exercise_native_tool_evidence(contract, exported=False)


async def test_exported_native_tool_return_captured_as_evidence(contract):
    await _exercise_native_tool_evidence(contract, exported=True)


async def _exercise_plan_evidence_completion(contract, *, exported):
    from pydantic_ai.messages import ModelRequest, ToolReturnPart
    import json
    from .test_external_mcp import configure_probe

    configure_probe(contract)
    calls = 0

    def model(messages, info):
        nonlocal calls
        calls += 1
        returns = {p.tool_call_id: p.content for m in messages if isinstance(m, ModelRequest)
                   for p in m.parts if isinstance(p, ToolReturnPart)}
        def payload(call_id):
            value = returns[call_id]
            return json.loads(value) if isinstance(value, str) else value

        completion = {"step_id": "read", "evidence_ids": ["premise"]}
        if calls == 1:
            return ModelResponse(parts=[
                ToolCallPart("agent__add_evidence", {"id": "premise", "type": "observation",
                             "statement": "User said 21 C", "source_refs": ["C1"]}, "add"),
                ToolCallPart("agent__create_plan", {"goal": "Check temperature", "steps": [
                    {"id": "read", "description": "Check", "status": "in_progress"}]}, "start"),
            ])
        if calls == 2:
            assert payload("add")["status"] == "success"
            assert payload("add")["evidence_id"] == "premise"
            assert payload("add")["evidence_ref"] == "E1"
            return ModelResponse(parts=[
                ToolCallPart("agent__complete_plan_step", completion, "early"),
                ToolCallPart("agent__add_evidence", {"id": "bad", "type": "observation",
                             "statement": "Unknown", "source_refs": ["S999"]}, "bad"),
            ])
        if calls == 3:
            assert "separate model response" in str(returns["early"])
            assert payload("bad")["status"] == "error"
            return ModelResponse(parts=[ToolCallPart("agent__complete_plan_step", completion, "complete")])
        if calls == 4:
            assert payload("complete")["status"] == "updated"
            assert payload("complete")["plan"]["steps"][0]["evidence_ids"] == ["premise"]
            return ModelResponse(parts=[ToolCallPart("agent__remove_evidence",
                                                    {"evidence_ids": ["premise"]}, "remove")])
        assert payload("remove")["status"] == "error"
        assert "protected" in str(returns["remove"])
        return ModelResponse(parts=[TextPart("done")])

    builder = contract.builder()
    if not exported:
        builder.with_main_agent(Agent(FunctionModel(model)))
    async with builder.build() as sdk:
        if exported:
            result = await sdk.get_main_agent().run("User said 21 C", model=FunctionModel(model))
            assert result.output == "done"
        else:
            assert (await sdk.ask("User said 21 C")).answer == "done"
    assert calls == 5


async def test_override_plan_evidence_completion_barrier(contract):
    await _exercise_plan_evidence_completion(contract, exported=False)


async def test_exported_plan_evidence_completion_barrier(contract):
    await _exercise_plan_evidence_completion(contract, exported=True)
