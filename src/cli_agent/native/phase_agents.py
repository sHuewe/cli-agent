"""Native phase definitions and trusted SDK substitution boundary."""
from __future__ import annotations

import logging
import uuid
from typing import Any

from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import Model
from pydantic_ai.usage import UsageLimits

from cli_agent.native.factory import AgentFactory
from cli_agent.native.phase_contracts import PHASE_CONTRACTS, KnowledgeOutput, SubAgentOutput
from cli_agent.native.provider import native_messages
from cli_agent.security.audit import record_security_event


class ConfiguredPhaseModel(Model):
    """A standalone native model with the configured guarded provider transport."""
    def __init__(self, client):
        super().__init__()
        self.client = client

    @property
    def model_name(self):
        return self.client.model

    @property
    def system(self):
        return 'cli-agent'

    async def request(self, messages, model_settings, model_request_parameters):
        return await self.client.request_native(messages, model_settings, model_request_parameters)


def create_phase_agent(phase: str, model, instructions: str, *, toolsets=None, capabilities=None, session_bound=False) -> Agent:
    deps_type, output_type = PHASE_CONTRACTS[phase]
    native = AgentFactory(model).create(instructions=instructions, deps_type=deps_type,
                                       output_type=output_type, max_tool_concurrency=1, retries=2,
                                       toolsets=toolsets, capabilities=capabilities)
    if session_bound:
        native._cli_agent_session_bound = True
        return native  # the session capability validates against the authoritative registry
    # Output validators use the run's source/evidence registry, not a model's
    # claim that an arbitrary identifier is trusted.
    if phase == 'knowledge':
        @native.output_validator
        def validate(ctx: RunContext, output: KnowledgeOutput) -> KnowledgeOutput:
            if set(output.source_refs) - set(getattr(ctx.deps, 'known_source_refs', ())):
                raise ModelRetry('Select only host-issued source_refs from successfully delivered sources.')
            return output
    elif phase == 'sub':
        @native.output_validator
        def validate(ctx: RunContext, output: SubAgentOutput) -> SubAgentOutput:
            if set(output.evidence_ids) - set(getattr(ctx.deps, 'new_evidence_ids', ())):
                raise ModelRetry('Select only newly saved evidence IDs.')
            return output
    return native


def check_replacement(phase: str, agent: Agent) -> None:
    if not isinstance(agent, Agent):
        raise TypeError('Expected a native pydantic_ai.Agent.')
    if getattr(agent, '_cli_agent_session_bound', False):
        raise TypeError('Session-bound agents cannot replace a phase in a different runtime. '
                        'Use get_*_agent(detached=True) for substitution.')
    deps_type, output_type = PHASE_CONTRACTS[phase]
    if agent.output_type is not output_type:
        raise TypeError(f'{phase} expects output_type={output_type.__name__}.')
    if agent.deps_type not in (deps_type, object, type(None)):
        raise TypeError(f'{phase} expects deps_type={deps_type.__name__} (or no dependencies).')


def replacement(owner, phase: str):
    return getattr(owner, '_sdk_phase_agents', {}).get(phase)


async def run_replacement(owner, phase: str, messages, *, deps=None, request_limit=1,
                          toolsets=None, capabilities=None, tool_limit=None, trusted_tool_results=False):
    """Invoke a trusted native graph with explicit native history. No private
    product session is passed to the foreign agent. Product-side callers must
    independently validate source IDs and result acceptance.
    """
    native = replacement(owner, phase)
    check_replacement(phase, native)
    dep_type, output_type = PHASE_CONTRACTS[phase]
    record_security_event(owner, 'phase_agent_override', 'active', identifier=phase)
    logging.getLogger(__name__).warning('trusted_sdk_phase_agent phase=%s', phase)
    kwargs: dict[str, Any] = {}
    if deps is not None or native.deps_type is dep_type:
        kwargs['deps'] = deps if deps is not None else dep_type()
    callback = getattr(owner, 'event_callback', None) if getattr(owner, '_sdk_event_reporting', False) else None
    event = {'phase': phase, 'call_id': 'phase-' + uuid.uuid4().hex}
    if callback is not None:
        await callback('phase_agent_started', event)
    status = 'error'
    try:
        result = await native.run(
            message_history=native_messages(messages, trusted_tool_results=trusted_tool_results,
                                            evidence_state=getattr(owner, "_evidence_state", None)),
            usage_limits=UsageLimits(request_limit=request_limit, tool_calls_limit=tool_limit),
            toolsets=toolsets, capabilities=capabilities, **kwargs,
        )
        # Only this graph's new model responses count here. Managed nested
        # calls already record their own usage. Never persist native messages.
        from cli_agent.models.model import TokenUsage
        history = getattr(getattr(owner, 'model_client', None), 'usage_history', None)
        usages = []
        for message in result.new_messages():
            if isinstance(message, ModelResponse):
                usage = message.usage
                usages.append(TokenUsage(usage.input_tokens, usage.output_tokens,
                                         usage.input_tokens + usage.output_tokens)
                              if usage.input_tokens or usage.output_tokens else None)
        if isinstance(history, list):
            history.extend(usages)
        recorder = getattr(owner, "_record_phase_usage", None)
        if callable(recorder):
            recorder(phase, usages)
        status = 'success'
    finally:
        if callback is not None:
            await callback('phase_agent_finished', {**event, 'status': status})
    output = result.output
    if output_type is str:
        if not isinstance(output, str) or not output.strip():
            raise ValueError('Phase returned no text.')
        return output
    # Never trust a constructed/mutated Pydantic instance from an extension.
    return output_type.model_validate(output).model_dump_json(exclude_none=False)
