"""These tests fail if a public request uses a bespoke agent/model loop."""
from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIChatModel

from cli_agent.native.runtime import ProjectedModel

from .harness import call, calls, offered, contains
from .test_knowledge_and_delegation import setup_repository, read_concept, select_concept, FACT


async def test_sdk_executes_actual_native_graph_and_provider(contract, monkeypatch):
    graphs, provider_requests = [], []
    original_run = Agent.run
    original_request = OpenAIChatModel.request

    async def run(self, *args, **kwargs):
        assert isinstance(self.model, ProjectedModel)
        graphs.append(self.model.phase.phase)
        return await original_run(self, *args, **kwargs)

    async def request(self, *args, **kwargs):
        provider_requests.append(self.model_name)
        return await original_request(self, *args, **kwargs)

    monkeypatch.setattr(Agent, "run", run)
    monkeypatch.setattr(OpenAIChatModel, "request", request)
    contract.project(agent_options="planning_enabled = true")
    async def approve(*_args):
        return True

    def write(req):
        assert "os__write_file" in offered(req)
        return calls(call("os__write_file", {"path": "native.txt", "content": "native-run"}))

    contract.provider.script('{"plan":null}', write, "done")
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Create native.txt")).answer == "done"
    assert (contract.workspace / "native.txt").read_text() == "native-run"
    assert graphs == ["planning", "main"]
    assert provider_requests == ["contract-model"] * 3


async def test_native_knowledge_run_and_main_are_distinct_graphs(contract, monkeypatch):
    graphs = []
    original = Agent.run

    async def run(self, *args, **kwargs):
        assert isinstance(self.model, ProjectedModel)
        graphs.append(self.model.phase.phase)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(Agent, "run", run)
    setup_repository(contract)

    def finish(req):
        assert contains(req, FACT)
        return "grounded"

    contract.provider.script(read_concept, select_concept, finish)
    async with contract.builder().build() as agent:
        assert (await agent.ask("Read the contract concept")).answer == "grounded"
    assert graphs == ["knowledge", "main"]
