"""One managed native graph for tool-bearing product phases.

Individual phases own their prompts, effect scope, outcome validators and
budgets. Pydantic AI owns iteration, deferral and output-validation retries.
"""
from __future__ import annotations

from pydantic_ai.capabilities import HandleDeferredToolCalls
from pydantic_ai.models import Model
from pydantic_ai import NativeOutput, PromptedOutput, ToolOutput
from pydantic_ai.usage import UsageLimits

from cli_agent.native.factory import AgentFactory
from cli_agent.native.toolsets import PolicyToolset
from cli_agent.native.phase_contracts import PHASE_CONTRACTS
from cli_agent.native.phase_output import (
    OUTPUT_NAME, STRUCTURED_PHASES, PhaseOutputFeedback, TextPhaseOutput, supports_native_output,
)
from cli_agent.settings.config import validate_output_mode


PLANNING_OUTPUT_RETRIES = 3


class ProjectedModel(Model):
    """Expose only the effective definitions and authorized phase transcript."""

    def __init__(self, phase, *, output_mode=None):
        super().__init__()
        self.phase = phase
        self.output_mode = output_mode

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
        if self.output_mode is not None:
            output_tools = model_request_parameters.output_tools
            if OUTPUT_NAME in self.phase.offered_names:
                raise RuntimeError("Managed output must be separate from the effect catalog.")
            # The output retry hook runs after toolset discovery.
            if getattr(self.phase, "output_only", False):
                definitions = []
            if self.output_mode == "tool":
                if [t.name for t in output_tools] != [OUTPUT_NAME]:
                    raise RuntimeError("Managed tool output requires exactly one output tool.")
                return await self.phase.request(definitions, projected=projected, output_tools=output_tools)
            if output_tools or model_request_parameters.output_object is None:
                raise RuntimeError("Managed text output requires the typed output schema, without output tools.")
            text_output = TextPhaseOutput(self.output_mode, model_request_parameters.output_object)
            return await self.phase.request(definitions, projected=projected, text_output=text_output)
        return await self.phase.request(definitions, projected=projected)


async def run_managed_graph(phase, *, prompt, request_limit, retries, validate, capabilities=()):
    """Configure and run one native graph; never execute a second model loop."""
    mode = None
    if phase.phase in STRUCTURED_PHASES:
        config_phase = "sub_run" if phase.phase == "sub" else phase.phase
        configured = validate_output_mode(
            getattr(phase.agent, f"{config_phase}_output_mode", "tool"), section=f"agent.{config_phase}",
        )
        if supports_native_output(phase.agent.model_client):
            mode = configured
        elif configured != "tool":
            raise ValueError(f"{config_phase} output mode {configured} requires native model requests.")
    output_type = PHASE_CONTRACTS[phase.phase][1] if mode is not None else str
    output = output_type
    description = None
    if mode is not None:
        capabilities = [PhaseOutputFeedback(phase, mode=mode), *capabilities]
        validate = phase.validate_native
        if phase.phase == "planning":
            retries = {"tools": retries, "output": PLANNING_OUTPUT_RETRIES}
            description = "Submit the planning decision (plan or null) without executing any actions."
        if mode == "tool":
            output = ToolOutput(output_type, name=OUTPUT_NAME, description=description)
        elif mode == "prompted":
            # The host adds the actual schema to the projected system prompt.
            output = PromptedOutput(output_type, template=False, description=description)
        else:
            output = NativeOutput(output_type, description=description)
    native = AgentFactory(ProjectedModel(phase, output_mode=mode)).create(
        instructions="",
        output_type=output,
        deps_type=object, toolsets=[PolicyToolset(phase)],
        capabilities=[HandleDeferredToolCalls(phase.resolve_deferred), *capabilities],
        retries=retries, end_strategy="exhaustive", max_tool_concurrency=1,
    )
    native.output_validator(validate)
    result = await native.run(prompt, usage_limits=UsageLimits(request_limit=request_limit))
    return output_type.model_validate(result.output).model_dump_json() if mode is not None else result.output
