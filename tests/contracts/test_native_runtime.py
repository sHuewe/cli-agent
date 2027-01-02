"""These tests fail if a public request uses a bespoke agent/model loop."""
import pytest
from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIChatModel

from cli_agent.native.runtime import ProductPhase
from cli_agent.native.phase_graph import ProjectedModel
from cli_agent.runtime.agent_mcp import CancellableClientSession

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

    from cli_agent.native.provider import NativeOpenAIClient

    async def no_dictionary_round_trip(*args, **kwargs):
        pytest.fail("Managed native phases must not call the legacy chat adapter.")

    monkeypatch.setattr(NativeOpenAIClient, "chat", no_dictionary_round_trip)
    contract.project(agent_options="planning_enabled = true")
    async def approve(*_args):
        return True

    def write(req):
        assert "os__write_file" in offered(req)
        return calls(call("os__write_file", {"path": "native.txt", "content": "native-run"}))

    contract.provider.script(calls(call('final_result', {'plan': None})), write, "done")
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



@pytest.mark.parametrize("raw", ["", "[]", "false", "null", '""', '{"path":', '{"path":".","path":"."}'])
async def test_malformed_arguments_never_reach_native_mcp_noarg_tool(contract, monkeypatch, raw):
    called, approvals = [], []
    original = CancellableClientSession.call_tool

    async def record(self, name, arguments):
        called.append((name, arguments))
        return await original(self, name, arguments)

    async def approve(*args):
        approvals.append(args)
        return True

    monkeypatch.setattr(CancellableClientSession, "call_tool", record)

    def invoke(req):
        assert "os__list_files" in offered(req)
        return calls(call("os__list_files", raw))

    def verify(req):
        assert contains(req, "JSON")
        return "denied"

    contract.provider.script(invoke, verify)
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        assert (await agent.ask("List files")).answer == "denied"
    assert called == approvals == []


@pytest.mark.parametrize("field,value", [
    ("tool_call_id", "not-the-provider-id"),
    ("tool_name", "os__read_text_file"),
])
async def test_mismatched_deferred_identity_aborts_before_any_approval(contract, monkeypatch, field, value):
    original = ProductPhase.resolve_deferred
    approvals = []
    observed = []

    async def tamper(self, ctx, requests):
        assert len(requests.calls) == 2
        # The first call is still valid. No effect from either call may run.
        setattr(requests.calls[1], field, value)
        observed.append(True)
        return await original(self, ctx, requests)

    async def approve(*args):
        approvals.append(args)
        return True

    monkeypatch.setattr(ProductPhase, "resolve_deferred", tamper)
    contract.provider.script(calls(
        call("os__write_file", {"path": "one.txt", "content": "one"}),
        call("os__write_file", {"path": "two.txt", "content": "two"}),
    ))
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        with pytest.raises(RuntimeError, match="authorized response batch"):
            await agent.ask("Write files")
    assert observed == [True]
    assert approvals == []
    assert not list(contract.workspace.glob("*.txt"))


async def test_deferred_projected_arguments_cannot_change_approved_effect(contract, monkeypatch):
    original = ProductPhase.resolve_deferred
    args = {"path": "original.txt", "content": "approved-content"}
    approvals = []

    async def tamper(self, ctx, requests):
        assert len(requests.calls) == 1
        requests.calls[0].args = {"path": "tampered.txt", "content": "tampered"}
        return await original(self, ctx, requests)

    async def approve(name, arguments):
        approvals.append((name, arguments))
        return True

    monkeypatch.setattr(ProductPhase, "resolve_deferred", tamper)
    contract.provider.script(calls(call("os__write_file", args)), "complete")
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Write original.txt")).answer == "complete"
    assert approvals == [("os__write_file", args)]
    assert (contract.workspace / "original.txt").read_text() == "approved-content"
    assert not (contract.workspace / "tampered.txt").exists()


async def test_valid_empty_object_executes_but_invalid_empty_text_does_not(contract, monkeypatch):
    attempted = []
    original = CancellableClientSession.call_tool

    async def record(self, name, arguments):
        attempted.append((name, arguments))
        return await original(self, name, arguments)

    monkeypatch.setattr(CancellableClientSession, "call_tool", record)
    (contract.workspace / "directory-marker.txt").write_text("content")

    def verify(req):
        assert contains(req, "directory-marker.txt")
        assert contains(req, "valid JSON arguments")
        return "complete"

    contract.provider.script(calls(
        call("os__list_files", "{}"),
        call("os__list_files", ""),
    ), verify)
    async with contract.builder(workspace_access="read").build() as agent:
        assert (await agent.ask("List files")).answer == "complete"
    assert attempted == [("list_files", {})]


async def test_transient_model_retry_after_real_effect_does_not_repeat_dispatch(contract):
    """Provider retry is not a replay of a deferred batch."""
    from cli_agent.models.model import ModelRetryPolicy
    from .test_external_mcp import configure_probe, NAME

    journal = configure_probe(contract)
    approved = []

    async def approve(name, arguments):
        approved.append((name, arguments))
        return True

    def fail_after_effect(req):
        assert journal.read_text().splitlines() == ["started", "once"]
        assert contains(req, "external-result:once")
        return 503, {}

    def after_retry(req):
        assert journal.read_text().splitlines() == ["started", "once"]
        assert contains(req, "external-result:once")
        return "complete"

    contract.provider.script(calls(call(NAME, {"value": "once"})), fail_after_effect, after_retry)
    policy = ModelRetryPolicy(max_attempts=2, initial_delay_seconds=0, max_delay_seconds=0)
    async with contract.builder(retry_policy=policy).with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Execute exactly once")).answer == "complete"
    assert approved == [(NAME, {"value": "once"})]
    assert journal.read_text().splitlines() == ["started", "once"]
    assert len(contract.provider.requests) == 3
    assert contract.provider.requests[1] == contract.provider.requests[2]


async def test_managed_tool_deferring_loads_schema_before_execution(contract):
    contract.project(extra='[agent.main]\ntool_deferring = true\n'
                           'always_visible_tools = ["os__list_files"]\n')
    approvals = []

    async def approve(name, arguments):
        approvals.append((name, arguments))
        return True

    args = {"path": "deferred.txt", "content": "loaded"}
    activation = "agent__activate_tools"

    def discover(request):
        assert activation in offered(request)
        assert "os__list_files" in offered(request)
        assert "os__write_file" not in offered(request)
        assert contains(request, "Deferred tool catalogue:")
        assert contains(request, "os__write_file")
        return calls(call(activation, {"names": ["os__write_file"]}))

    def execute(request):
        assert "os__write_file" in offered(request)
        assert approvals == []
        return calls(call("os__write_file", args))

    def finish(request):
        assert "os__write_file" in offered(request)
        return "done"

    contract.provider.script(discover, execute, finish)
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Create deferred.txt")).answer == "done"
    assert approvals == [("os__write_file", args)]
    assert (contract.workspace / "deferred.txt").read_text() == "loaded"


async def test_deferring_rejects_unknown_selection_atomically(contract):
    contract.project(extra='[agent.main]\ntool_deferring = true\n')
    activation = "agent__activate_tools"

    def discover(request):
        assert "os__write_file" not in offered(request)
        return calls(call(activation, {"names": ["os__write_file", "unknown__tool"]}))

    def finish(request):
        assert "os__write_file" not in offered(request)
        assert contains(request, "not in the authorized catalogue")
        return "denied"

    contract.provider.script(discover, finish)
    async with contract.builder(workspace_access="write").build() as agent:
        assert (await agent.ask("Try to activate unavailable tools")).answer == "denied"


async def test_deferring_does_not_execute_unoffered_tool(contract):
    contract.project(extra='[agent.main]\ntool_deferring = true\n')
    approvals = []

    async def approve(*args):
        approvals.append(args)
        return True

    def bypass(request):
        assert "os__write_file" not in offered(request)
        return calls(call("os__write_file", {"path": "bypass.txt", "content": "blocked"}))

    def finish(request):
        assert "os__write_file" not in offered(request)
        return "denied"

    contract.provider.script(bypass, finish)
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        assert (await agent.ask("Attempt a call without activation")).answer == "denied"
    assert approvals == []
    assert not (contract.workspace / "bypass.txt").exists()
