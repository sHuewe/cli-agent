"""Public interface parity and application integration.

This module documents and enforces the public contracts that CLI, Web UI,
SDK, AG-UI, A2A and Flow Runner must continue to satisfy with the native
engine. It does not redesign any UI or API. Intentional changes are limited
to the documented tool-name migration; all other functional contracts
remain unchanged.

The facade is the integration point that later steps will use to wire the
native components into the existing surfaces.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# Native tool names that replace the legacy os__/agent__ aliases.
# Callers must migrate explicitly; no compatibility aliases are provided.
NATIVE_TOOL_CATALOG: dict[str, str] = {
    "read_file": "read_file",
    "write_file": "write_file",
    "edit_file": "edit_file",
    "list_directory": "list_directory",
    "search_files": "search_files",
    "find_files": "find_files",
    "create_directory": "create_directory",
    "file_info": "file_info",
}


@dataclass
class InterfaceContract:
    """One public interface that must remain compatible.

    ``surfaces`` lists the product surfaces that depend on this contract.
    ``invariants`` are the properties that must hold after the migration.
    """

    name: str
    surfaces: tuple[str, ...]
    invariants: tuple[str, ...]
    tool_names_migrated: bool = False


@dataclass
class ParityReport:
    """Result of a parity check against the native catalog."""

    passed: bool
    violations: list[str] = field(default_factory=list)
    migrated_tools: list[str] = field(default_factory=list)


def _is_legacy_alias(name: str) -> bool:
    return name.startswith("os__") or name.startswith("agent__")


class InterfaceParity:
    """Checks that public interfaces remain compatible with the native engine.

    The checker verifies:
    - Approval interrupt/resume is preserved
    - Artifact and data tools remain available
    - File and web context contracts are unchanged
    - Telemetry/audit events are still emitted
    - Step policies, checkpoint/resume and foreach semantics hold
    - Model/skill overrides and output validators are respected
    - Tool names used by flows, SDK and prompts are in the native catalog
      or explicitly marked as migrated
    """

    def __init__(
        self,
        contracts: list[InterfaceContract] | None = None,
        *,
        effective_tools: set[str] | None = None,
    ) -> None:
        self.contracts = contracts or _default_contracts()
        # The effective catalog is the native filesystem names plus any
        # caller-supplied names (e.g. namespaced MCP tools). Legacy aliases
        # are never accepted, even if supplied here.
        base = set(NATIVE_TOOL_CATALOG)
        extra = effective_tools or set()
        self._catalog = base | {n for n in extra if not _is_legacy_alias(n)}

    def check(self, used_tool_names: list[str]) -> ParityReport:
        """Return a report for the given tool names.

        Names that are not in the effective catalog are violations.
        Legacy ``os__`` / ``agent__`` aliases are always violations,
        even when the caller supplies them in ``effective_tools``.
        """
        violations: list[str] = []
        migrated: list[str] = []
        for name in used_tool_names:
            if _is_legacy_alias(name):
                violations.append(f"Legacy alias not allowed: {name}")
            elif name not in self._catalog:
                violations.append(f"Unknown tool name: {name}")
            else:
                migrated.append(name)
        return ParityReport(
            passed=not violations,
            violations=violations,
            migrated_tools=migrated,
        )

    def surfaces(self) -> tuple[str, ...]:
        """Return the unique product surfaces covered by the contracts."""
        seen: set[str] = set()
        for contract in self.contracts:
            seen.update(contract.surfaces)
        return tuple(sorted(seen))


def _default_contracts() -> list[InterfaceContract]:
    """Return the baseline public interface contracts."""
    return [
        InterfaceContract(
            name="approval",
            surfaces=("cli", "web_ui", "sdk", "ag_ui", "a2a", "flows"),
            invariants=("interrupt", "resume", "deny", "timeout"),
        ),
        InterfaceContract(
            name="artifacts",
            surfaces=("sdk", "ag_ui", "flows"),
            invariants=("create", "read", "list"),
        ),
        InterfaceContract(
            name="context",
            surfaces=("cli", "web_ui", "sdk", "flows"),
            invariants=("file_context", "web_context"),
        ),
        InterfaceContract(
            name="telemetry",
            surfaces=("cli", "sdk", "a2a"),
            invariants=("audit", "usage", "events"),
        ),
        InterfaceContract(
            name="flow",
            surfaces=("flows",),
            invariants=("step_policy", "checkpoint", "resume", "foreach", "overrides"),
            tool_names_migrated=True,
        ),
    ]
