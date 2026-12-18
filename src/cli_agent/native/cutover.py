"""Engine cutover: native engine is the sole productive path.

This module marks the completion of the v1.2.0 Native-first Agent Engine
migration. The native Pydantic AI components are the only productive
path. Legacy tool aliases are rejected. Temporary switches and dual
engines are no longer part of the productive configuration.

The cutover does not redesign public interfaces. It only declares that
the native catalog and the native components are authoritative.
"""

from __future__ import annotations

from typing import Any

from cli_agent.native.interface_parity import NATIVE_TOOL_CATALOG, InterfaceParity


class EngineCutover:
    """Authoritative gate for the productive native engine.

    Parameters
    ----------
    version:
        The release version that this cutover belongs to.
    effective_tools:
        Additional tool names (for example namespaced MCP tools) that are
        valid in this configuration. Legacy aliases are never accepted,
        even when listed here.
    """

    def __init__(
        self,
        version: str = "1.2.0",
        *,
        effective_tools: set[str] | None = None,
    ) -> None:
        self.version = version
        self._parity = InterfaceParity(effective_tools=effective_tools)

    @property
    def productive_engine(self) -> str:
        """Return the name of the sole productive engine."""
        return "pydantic-ai"

    def is_legacy_alias(self, name: str) -> bool:
        """Return whether a tool name is a rejected legacy alias."""
        return name.startswith("os__") or name.startswith("agent__")

    def assert_productive(self, used_tool_names: list[str]) -> None:
        """Raise if any used name is a legacy alias or unknown.

        This is the gate that productive configurations must pass.
        """
        report = self._parity.check(used_tool_names)
        if not report.passed:
            raise ValueError(
                "Productive configuration contains rejected tool names: "
                + "; ".join(report.violations)
            )

    def native_components(self) -> tuple[str, ...]:
        """Return the native components that form the productive engine."""
        return (
            "AgentFactory",
            "NativeMainAgent",
            "create_native_model",
            "create_policy_aware_toolset",
            "create_workspace_filesystem",
            "NativePlanningPhase",
            "NativeKnowledgeAgent",
            "ImageExtractionPhase",
            "EvidenceValidationPhase",
            "NativeSkills",
            "SandboxPolicy",
            "NativeSubAgents",
            "InterfaceParity",
        )


def migration_notes() -> str:
    """Return the short migration notes for operators and flow authors.

    These notes are the authoritative summary of the intentional breaking
    change (tool names) and the preserved contracts.
    """
    return (
        "v1.2.0 uses native tool names only. Legacy os__/agent__ aliases "
        "are rejected. Migrate allowlists, approvals, flow policies and "
        "SDK calls to the native catalog. All other public contracts "
        "(approval, flow, telemetry, context, evidence) are unchanged."
    )


def create_productive_session(
    *,
    session_id: str = "session",
    instructions: str = "You are a helpful assistant.",
    model: str | Any = "test",
) -> Any:
    """Return a native session that is the productive execution path.

    Public entry points that declare a productive configuration must use
    this factory. The returned object is a NativeMainAgent backed by the
    native AgentFactory. Legacy aliases are not accepted.
    """
    from cli_agent.native.factory import AgentFactory
    from cli_agent.native.main_agent import NativeMainAgent

    factory = AgentFactory(model=model)
    agent = factory.create(instructions=instructions)
    return NativeMainAgent(agent, session_id=session_id)
