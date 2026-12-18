"""Native Pydantic AI foundation for cli-agent v1.2.0.

This package defines the slim Agent Factory and Run Context interfaces
that subsequent migration steps will build upon. Experimental code from
pydantic-ai-experimental is used only as a reference, not copied.

Sub-PR 03 adds native model providers with secure transport.
Sub-PR 04 adds policy-aware native toolsets, MCP contract binding and
approval integration.
Sub-PR 05 adds a thin NativeMainAgent facade for session lifecycle
(history, reset, streaming, cancellation, usage).
Sub-PR 06 adds a workspace-scoped native FileSystem (Harness) with
explicit tool allowlists and sensitive-file denials.
Sub-PR 07 adds a native planning phase with read-only toolset, plan
handoff, abort and simple phase budgets.
Sub-PR 08 adds a native Knowledge agent with typed selection, restricted
toolset and preserved root / reentry / required-best-effort rules.
Sub-PR 09 adds native image extraction and evidence validation phases
with typed outputs, no tool access and no raw-image re-transmission.
Sub-PR 10 adds native Skills with controlled runtime bindings. Script
execution remains gated by administrative approval; no host execution.
Sub-PR 11 adds a native sandbox policy layer: pinned image, offline
default, admin approval, resource limits and deterministic cleanup.
Sub-PR 12 adds native SubAgents with bounded delegation. Children get
only their own tools and skills; no recursive delegation or privilege
inheritance. A2A only to approved peers.
Sub-PR 13 adds public interface parity checks. Legacy tool aliases are
rejected; approval, flow, telemetry and context contracts are preserved.
Sub-PR 14 marks the native engine as the sole productive path and adds
the migration guide. Legacy aliases are rejected in productive configs.
"""

from .factory import AgentFactory, DefaultRunContext, RunContext, create_poc_agent
from .models import create_native_model, create_native_vision_model, create_secure_http_client
from .filesystem import WorkspaceFileSystemPolicy, create_workspace_filesystem
from .main_agent import NativeMainAgent
from .image_evidence import EvidenceValidation, EvidenceValidationPhase, ImageExtraction, ImageExtractionPhase
from .knowledge import KnowledgePolicy, KnowledgeRunResult, KnowledgeSelection, NativeKnowledgeAgent, selection_schema
from .planning import NativePlanningPhase, PhaseBudget, PhaseSequence, PlanningPhaseResult
from .sandbox import SandboxExecution, SandboxPolicy, create_sandbox_execution
from .cutover import EngineCutover, migration_notes
from .interface_parity import InterfaceParity, NATIVE_TOOL_CATALOG, ParityReport
from .subagents import DelegationBudget, EvidenceHandoff, NativeSubAgents, SubAgentSpec
from .skills import NativeSkills, SkillBinding, SkillSelection
from .toolsets import (
    ToolPolicy,
    create_combined_policy_toolset,
    create_policy_aware_toolset,
    verify_mcp_contract,
)

__all__ = [
    "AgentFactory",
    "DefaultRunContext",
    "RunContext",
    "create_poc_agent",
    "create_native_model",
    "create_native_vision_model",
    "create_secure_http_client",
    "ToolPolicy",
    "create_combined_policy_toolset",
    "create_policy_aware_toolset",
    "verify_mcp_contract",
    "NativeMainAgent",
    "WorkspaceFileSystemPolicy",
    "create_workspace_filesystem",
    "NativePlanningPhase",
    "PhaseBudget",
    "PhaseSequence",
    "PlanningPhaseResult",
    "KnowledgePolicy",
    "KnowledgeRunResult",
    "KnowledgeSelection",
    "NativeKnowledgeAgent",
    "selection_schema",
    "EvidenceValidation",
    "EvidenceValidationPhase",
    "ImageExtraction",
    "ImageExtractionPhase",
    "NativeSkills",
    "SkillBinding",
    "SkillSelection",
    "SandboxExecution",
    "SandboxPolicy",
    "create_sandbox_execution",
    "DelegationBudget",
    "EvidenceHandoff",
    "NativeSubAgents",
    "SubAgentSpec",
    "InterfaceParity",
    "NATIVE_TOOL_CATALOG",
    "ParityReport",
    "EngineCutover",
    "migration_notes",
]
