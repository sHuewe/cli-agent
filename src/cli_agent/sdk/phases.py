"""Public phase contracts and native agent factories.

Tool-bearing phases can bind native constructor toolsets to a live SDK
session. Detached definitions remain available for independent configuration.
"""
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


def configured_phase_agent(phase, config, policy, *, workspace, system_prompt_override, sdk=None):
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
    from cli_agent.state.evidence_validation import VALIDATION_SYSTEM_PROMPT
    from cli_agent.state.sub_runs import SUB_RUN_RULES
    base = _resolve_base_system_prompt(workspace.resolve(), config.agent.system_prompt,
                                       system_prompt_override, ()) or BASE_SYSTEM_PROMPT
    knowledge_prompt = (CHROMA_KNOWLEDGE_PROMPT if config.knowledge_vector and config.knowledge_vector.mode == 'chroma'
                        else HYBRID_OKF_KNOWLEDGE_PROMPT if config.knowledge_vector else KNOWLEDGE_SYSTEM_PROMPT)
    instructions = {
        'main': base,
        'planning': PLANNING_PROMPT + '\n\nConfigured domain guidance (preparation only):\n' + base,
        'knowledge': knowledge_prompt + '\n\n' + KNOWLEDGE_COVERAGE_PROMPT,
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
    if sdk is not None and phase in BOUND_PHASES:
        toolset = SessionPhaseToolset()
        return create_phase_agent(phase, ConfiguredPhaseModel(client), "",
                                  toolsets=[toolset],
                                  capabilities=[SessionPhaseCapability(sdk, phase, toolset)],
                                  session_bound=True)
    return create_phase_agent(phase, ConfiguredPhaseModel(client), instructions)
