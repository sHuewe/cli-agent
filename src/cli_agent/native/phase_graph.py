"""One managed native graph for tool-bearing product phases.

Individual phases own their prompts, effect scope, outcome validators and
budgets. Pydantic AI owns iteration, deferral and output-validation retries.
"""
from __future__ import annotations

from pydantic_ai.capabilities import HandleDeferredToolCalls
from pydantic_ai.models import Model
from pydantic_ai import ToolOutput
from pydantic_ai.usage import UsageLimits

from cli_agent.native.factory import AgentFactory
from cli_agent.native.toolsets import PolicyToolset
from cli_agent.native.phase_contracts import PHASE_CONTRACTS
from cli_agent.native.phase_output import OUTPUT_NAME, STRUCTURED_PHASES, PhaseOutputFeedback, supports_native_output


PLANNING_OUTPUT_RETRIES = 3


class ProjectedModel(Model):
    """Expose only the effective definitions and authorized phase transcript."""

    def __init__(self, phase, *, structured=False):
        super().__init__()
        self.phase = phase
        self.structured = structured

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
        projected = messages if native_names else None
        if self.structured:
            output_tools = model_request_parameters.output_tools
            if [t.name for t in output_tools] != [OUTPUT_NAME] or OUTPUT_NAME in self.phase.offered_names:
                raise RuntimeError("Managed output must be separate from the effect catalog.")
            # The output retry hook runs after toolset discovery.
            if getattr(self.phase, "output_only", False):
                definitions = []
            return await self.phase.request(definitions, projected=projected, output_tools=output_tools)
        return await self.phase.request(definitions, projected=projected)


async def run_managed_graph(phase, *, prompt, request_limit, retries, validate, capabilities=()):
    """Configure and run one native graph; never execute a second model loop."""
    structured = phase.phase in STRUCTURED_PHASES and supports_native_output(phase.agent.model_client)
    output_type = PHASE_CONTRACTS[phase.phase][1] if structured else str
    output_description = None
    if structured:
        capabilities = [PhaseOutputFeedback(phase), *capabilities]
        validate = phase.validate_native
        if phase.phase == "planning":
            retries = {"tools": retries, "output": PLANNING_OUTPUT_RETRIES}
            output_description = "Submit the planning decision (plan or null) without executing any actions."
    native = AgentFactory(ProjectedModel(phase, structured=structured)).create(
        instructions="",
        output_type=ToolOutput(output_type, name=OUTPUT_NAME, description=output_description) if structured else str,
        deps_type=object, toolsets=[PolicyToolset(phase)],
        capabilities=[HandleDeferredToolCalls(phase.resolve_deferred), *capabilities],
        retries=retries, end_strategy="exhaustive", max_tool_concurrency=1,
    )
    native.output_validator(validate)
    result = await native.run(prompt, usage_limits=UsageLimits(request_limit=request_limit))
    return output_type.model_validate(result.output).model_dump_json() if structured else result.output
