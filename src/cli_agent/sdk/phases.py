"""Public phase contracts and native agent factories.

Tool-bearing phases can bind native constructor toolsets to a live SDK
session. Detached definitions remain available for independent configuration.
"""
from typing import Any, Callable

from pydantic_ai import DeferredToolResults
from pydantic_ai.capabilities import HandleDeferredToolCalls
from pydantic_ai.tools import DeferredToolRequests, RunContext

from cli_agent.native.phase_contracts import (
    PlanStep, Plan, OpenQuestion, PlanningOutput, KnowledgeOutput,
    EvidenceValidationOutput, SubAgentOutput, PlanningDependencies,
    KnowledgeDependencies, MainDependencies, ImageExtractionDependencies,
    EvidenceValidationDependencies, SubAgentDependencies,
)

__all__ = ["PlanStep", "Plan", "OpenQuestion", "PlanningOutput", "KnowledgeOutput",
           "EvidenceValidationOutput", "SubAgentOutput", "PlanningDependencies",
           "KnowledgeDependencies", "MainDependencies", "ImageExtractionDependencies",
           "EvidenceValidationDependencies", "SubAgentDependencies"]


DeferredHandler = Callable[[RunContext, DeferredToolRequests], DeferredToolResults | None]


def configured_phase_agent(
    phase,
    config,
    policy,
    *,
    workspace,
    system_prompt_override,
    sdk=None,
    deferred_handler: DeferredHandler | None = None,
):
    from cli_agent.models.model_factory import create_model_client
    from cli_agent.native.phase_agents import ConfiguredPhaseModel, create_phase_agent
    from cli_agent.platform.execution import _resolve_base_system_prompt
    from cli_agent.runtime.agent import BASE_SYSTEM_PROMPT
    from cli_agent.runtime.planning import PLANNING_PROMPT
    from cli_agent.runtime.agent_prompts import (
        CHROMA_KNOWLEDGE_PROMPT, HYBRID_OKF_KNOWLEDGE_PROMPT, KNOWLEDGE_SYSTEM_PROMPT,
        KNOWLEDGE_COVERAGE_PROMPT,
    )
    from cli_agent.runtime.image_extraction import IMAGE_EXTRACTION_PROMPT
    from cli_agent.evidence.validation import VALIDATION_SYSTEM_PROMPT
    from cli_agent.state.sub_runs import SUB_RUN_RULES
    base = _resolve_base_system_prompt(workspace.resolve(), config.agent.system_prompt,
                                       system_prompt_override, ()) or BASE_SYSTEM_PROMPT
    from cli_agent.runtime.generic_knowledge import GENERIC_KNOWLEDGE_PROMPT
    knowledge_prompt = (GENERIC_KNOWLEDGE_PROMPT if config.knowledge is not None
                        else CHROMA_KNOWLEDGE_PROMPT if config.knowledge_vector and config.knowledge_vector.mode == 'chroma'
                        else HYBRID_OKF_KNOWLEDGE_PROMPT if config.knowledge_vector else KNOWLEDGE_SYSTEM_PROMPT)
    instructions = {
        'main': base,
        'planning': PLANNING_PROMPT + '\n\nConfigured domain guidance (preparation only):\n' + base,
        'knowledge': knowledge_prompt if config.knowledge is not None else knowledge_prompt + '\n\n' + KNOWLEDGE_COVERAGE_PROMPT,
        'sub': SUB_RUN_RULES,
        'image_extraction': IMAGE_EXTRACTION_PROMPT,
        'evidence_validation': VALIDATION_SYSTEM_PROMPT,
    }[phase]
    model_config = config.model
    if phase == 'image_extraction':
        if config.vision is None or not config.vision.enabled:
            raise ValueError('Image extraction requires vision.enabled in the SDK configuration.')
        model_config = config.vision.resolve(model_config)
    client = create_model_client(model_config, network=policy.network,
                                 credential_rules=policy.model_credentials)
    from .session_phases import BOUND_PHASES, SessionPhaseCapability, SessionPhaseToolset
    capabilities: list[Any] = []
    if deferred_handler is not None:
        # Custom handler takes precedence over the session capability's own resolver.
        capabilities.append(HandleDeferredToolCalls(handler=deferred_handler))
    if sdk is not None and phase in BOUND_PHASES:
        toolset = SessionPhaseToolset()
        capabilities.append(SessionPhaseCapability(sdk, phase, toolset))
        return create_phase_agent(phase, ConfiguredPhaseModel(client), "",
                                  toolsets=[toolset],
                                  capabilities=capabilities,
                                  session_bound=True)
    if capabilities:
        return create_phase_agent(phase, ConfiguredPhaseModel(client), instructions,
                                  capabilities=capabilities)
    return create_phase_agent(phase, ConfiguredPhaseModel(client), instructions)
