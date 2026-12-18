"""Native Pydantic AI integration.

The actual phase graph is implemented in runtime.py. Modules for later
capability migrations remain experimental until wired to the product runtime.
"""
import os

# A user-defined provider is the only permitted model-network destination.
# Disable library background version requests and unsolicited startup output.
os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
os.environ["PYDANTIC_AI_NO_BANNER"] = "1"

from .factory import AgentFactory, DefaultRunContext, RunContext, create_poc_agent
from .models import create_native_model, create_native_vision_model, create_secure_http_client
from .filesystem import WorkspaceFileSystemPolicy, create_workspace_filesystem
from .main_agent import NativeMainAgent
from .image_evidence import EvidenceValidation, EvidenceValidationPhase, ImageExtraction, ImageExtractionPhase
from .sandbox import SandboxExecution, SandboxPolicy, create_sandbox_execution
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
]
