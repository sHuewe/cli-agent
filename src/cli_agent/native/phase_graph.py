"""One managed native graph for tool-bearing product phases.

Individual phases own their prompts, effect scope, outcome validators and
budgets. Pydantic AI owns iteration, deferral and output-validation retries.
"""
from __future__ import annotations

from pydantic_ai.capabilities import HandleDeferredToolCalls
from pydantic_ai.models import Model
from pydantic_ai.usage import UsageLimits

from cli_agent.native.factory import AgentFactory
from cli_agent.native.toolsets import PolicyToolset


class ProjectedModel(Model):
    """Expose only the effective definitions and authorized phase transcript."""

    def __init__(self, phase):
        super().__init__()
        self.phase = phase

    @property
    def model_name(self):
        return str(getattr(self.phase.agent.model_client, "model", "cli-agent"))

    @property
    def system(self):
        return "cli-agent"

    async def request(self, messages, model_settings, model_request_parameters):
        # The policy catalog still authorizes the graph's effective typed
        # definitions. Evidence projection is provided by its capability.
        native_names = getattr(self.phase, "native_evidence_names", frozenset())
        definitions = [t for t in model_request_parameters.function_tools if t.name in self.phase.offered_names]
        return await self.phase.request(definitions, projected=messages if native_names else None)


async def run_managed_graph(phase, *, prompt, request_limit, retries, validate, capabilities=()):
    """Configure and run one native graph; never execute a second model loop."""
    native = AgentFactory(ProjectedModel(phase)).create(
        instructions="", deps_type=object, toolsets=[PolicyToolset(phase)],
        capabilities=[HandleDeferredToolCalls(phase.resolve_deferred), *capabilities],
        retries=retries, end_strategy="exhaustive", max_tool_concurrency=1,
    )
    native.output_validator(validate)
    result = await native.run(prompt, usage_limits=UsageLimits(request_limit=request_limit))
    return result.output
