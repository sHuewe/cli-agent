"""The local tokens command attributes actual native requests to their phase."""
from .harness import call, calls, offered
from .test_generic_knowledge import setup_sources, REENTRY

FINAL = "final_result"
START = "agent__start_sub_run"


def section(report, name):
    return next(block for block in report.split("\n\n") if block.startswith(name + ":"))


async def test_tokens_separates_planning_knowledge_main_and_each_sub_run(contract):
    setup_sources(contract, selection='["docs"]')
    config = contract.config.read_text(encoding="utf-8")
    contract.config.write_text(config.replace("[agent]\n", "[agent]\nplanning_enabled = true\n"),
                               encoding="utf-8")

    def prerequisite(req):
        assert offered(req) == {REENTRY, FINAL}
        return calls(call(REENTRY, {"question": "Find the prerequisite fact"}))

    def retrieval(req):
        assert "docs__knowledge_read" in offered(req)
        return calls(call("docs__knowledge_read", {"path": "fact.md"}))

    selection = calls(call(FINAL, {"source_refs": ["K1"], "coverage": "complete"}))
    no_plan = calls(call(FINAL, {"plan": None}))

    def delegate(task):
        def reply(req):
            assert START in offered(req)
            return calls(call(START, {"task": task, "skills": []}))
        return reply

    def child(req):
        assert START not in offered(req)
        assert FINAL in offered(req)
        return calls(call(FINAL, {"status": "partial", "summary": "No new finding",
                                  "evidence_ids": [], "confidence": "low", "uncertainties": []}))

    def reentry(req):
        assert REENTRY in offered(req)
        return calls(call(REENTRY, {"question": "Retrieve the detail again"}))

    contract.provider.script(
        prerequisite, retrieval, selection, no_plan,
        delegate("Inspect the first item independently"), "invalid result", child,
        delegate("Inspect the second item independently"), child,
        reentry, retrieval, selection, "done",
    )
    async with contract.builder(workspace_access="write").build() as agent:
        result = await agent.ask("Investigate two items")
        assert result.answer == "done"
        assert result.usage.model_calls == 13
        request_count = len(contract.provider.requests)
        report = (await agent.ask("tokens")).answer
        assert (await agent.ask("tokens")).answer == report
        assert len(contract.provider.requests) == request_count

    for name, count in (("Main-Loop", 4), ("Planning-Loop", 2),
                        ("Knowledge-Loop", 4), ("Sub-Runs (total)", 3),
                        ("Sub-Run 1", 2), ("Sub-Run 2", 1)):
        block = section(report, name)
        assert f"Model requests: {count}" in block
        assert f"Usage available: {count}/{count}" in block
        assert f"Total input: {count * 10} Tokens" in block
        assert f"Total output: {count * 5} Tokens" in block
        assert f"Total tokens: {count * 15} Tokens" in block
        assert "Maximum reported input in one request: 10 Tokens" in block


async def test_tokens_separates_validation_from_sub_run_usage(contract):
    import json
    contract.project(agent_options="evidence_validation_enabled = true")
    observation = "The user reported a temperature of 21 degrees."

    def delegate(req):
        return calls(call(START, {"task": "Check the user-provided observation", "skills": []}))

    def save(req):
        task = next(json.loads(m["content"]) for m in req["messages"]
                    if m["role"] == "user" and isinstance(m.get("content"), str)
                    and '"user_message_sources"' in m["content"])
        ref = task["user_message_sources"][0]["source_ref"]
        return calls(call("agent__add_evidence", {"id": "child", "type": "observation",
                          "statement": observation, "source_refs": [ref]}))

    def validate(req):
        assert not offered(req)
        return json.dumps({"status": "supported", "reason": "The provided source supports the observation."})

    complete = calls(call(FINAL, {"status": "completed", "summary": "Verified user observation",
                                 "evidence_ids": ["child"], "confidence": "high", "uncertainties": []}))
    contract.provider.script(delegate, save, validate, complete, "done")
    async with contract.builder(workspace_access="write").build() as agent:
        result = await agent.ask(observation)
        assert result.answer == "done"
        report = (await agent.ask("tokens")).answer
    assert "Model requests: 2" in section(report, "Main-Loop")
    assert "Model requests: 2" in section(report, "Sub-Runs (total)")
    assert "Model requests: 2" in section(report, "Sub-Run 1")
    assert "Model requests: 1" in section(report, "Evidence-Validation")
    assert result.usage.model_calls == 5


async def test_tokens_include_trusted_native_phase_replacements(contract):
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from cli_agent.sdk.phases import PlanningOutput, PlanningDependencies

    contract.project(agent_options="planning_enabled = true")

    def plan(messages, info):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"plan": None})])

    def main(messages, info):
        return ModelResponse(parts=[TextPart("done")])

    builder = contract.builder().with_planning_agent(
        Agent(FunctionModel(plan), output_type=PlanningOutput, deps_type=PlanningDependencies)
    ).with_main_agent(Agent(FunctionModel(main)))
    async with builder.build() as agent:
        result = await agent.ask("Plan and answer")
        assert result.answer == "done"
        report = (await agent.ask("tokens")).answer
    assert "Model requests: 1" in section(report, "Planning-Loop")
    assert "Model requests: 1" in section(report, "Main-Loop")
    assert result.usage.model_calls == 2
