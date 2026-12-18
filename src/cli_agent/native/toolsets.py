"""Policy-aware native toolsets for the Pydantic AI foundation.

This module binds cli-agent's administrative tool policy, allowlists,
approval rules and MCP contract fingerprints to the native Pydantic AI
toolset machinery (FilteredToolset, ApprovalRequiredToolset, PrefixedToolset).

Native tool names are used directly. There are no compatibility aliases
for legacy cli-agent tool names. An old name that is not present in the
effective allowlist is rejected at execution time.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from pydantic_ai import Agent, RunContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import (
    AbstractToolset,
    ApprovalRequiredToolset,
    CombinedToolset,
    FilteredToolset,
    FunctionToolset,
    PrefixedToolset,
)

from cli_agent.security.mcp_contracts import tool_contract_fingerprint


class ToolPolicy:
    """Runtime view of the effective tool policy for one agent run.

    The policy is the intersection of system admin rules, workspace rights,
    phase, flow step and session. It is evaluated before toolset composition
    and again at execution time.
    """

    def __init__(
        self,
        *,
        allowed_tools: Iterable[str] = (),
        approval_required: Iterable[str] = (),
        auto_approved: Iterable[str] = (),
        mcp_contract_hashes: dict[str, str] | None = None,
    ) -> None:
        self.allowed_tools: frozenset[str] = frozenset(allowed_tools)
        self.approval_required: frozenset[str] = frozenset(approval_required)
        self.auto_approved: frozenset[str] = frozenset(auto_approved)
        self.mcp_contract_hashes: dict[str, str] = dict(mcp_contract_hashes or {})

    def is_allowed(self, tool_name: str) -> bool:
        """Return True only when the tool is explicitly allowlisted."""
        return tool_name in self.allowed_tools

    def requires_approval(self, tool_name: str) -> bool:
        """Return True when the tool must be approved before execution.

        Auto-approved tools never require approval, even if they appear in
        the approval_required set. This matches the existing contract that
        an explicit auto-approval is an administrative decision.
        """
        if tool_name in self.auto_approved:
            return False
        return tool_name in self.approval_required


def _filter_by_allowlist(
    policy: ToolPolicy,
) -> Callable[[RunContext[Any], ToolDefinition], bool]:
    """Return a filter function that keeps only allowlisted tools."""

    def _filter(_ctx: RunContext[Any], tool_def: ToolDefinition) -> bool:
        return policy.is_allowed(tool_def.name)

    return _filter


def _approval_predicate(
    policy: ToolPolicy,
) -> Callable[[RunContext[Any], ToolDefinition, dict[str, Any]], bool]:
    """Return a predicate that marks tools requiring approval.

    Auto-approval is only honored when the live MCP contract matches the
    pinned fingerprint in ``policy.mcp_contract_hashes``. A missing or
    mismatched contract forces interactive approval, matching the existing
    ``_is_admin_auto_approved`` safeguard against contract drift.
    """

    def _needs_approval(
        _ctx: RunContext[Any], tool_def: ToolDefinition, _args: dict[str, Any]
    ) -> bool:
        name = tool_def.name
        if name in policy.auto_approved:
            expected = policy.mcp_contract_hashes.get(name)
            if expected is None:
                # No pinned contract → do not auto-approve.
                return True
            actual = tool_contract_fingerprint(
                name,
                tool_def.parameters_json_schema,
                tool_def.description,
            )
            if actual != expected:
                # Contract drift → require approval.
                return True
            return False  # pinned contract matches → auto-approve
        return name in policy.approval_required

    return _needs_approval


def create_policy_aware_toolset(
    tools: Iterable[Callable[..., Any]],
    *,
    policy: ToolPolicy,
    prefix: str | None = None,
) -> AbstractToolset[Any]:
    """Wrap plain tool functions into a policy-aware native toolset.

    Parameters
    ----------
    tools:
        Callables that will be registered as native tools. Their ``__name__``
        becomes the tool name unless the function is already a Tool object.
    policy:
        Effective allowlist and approval rules for this run.
    prefix:
        Optional namespace prefix (e.g. ``"mcp__server"``). The native
        ``PrefixedToolset`` always appends a single underscore, so the
        final tool name becomes ``f"{prefix}_{name}"``. Callers must
        allowlist the resulting name (``"mcp__server_read_file"``).
    """
    function_toolset = FunctionToolset(tools=list(tools))

    if prefix:
        # PrefixedToolset constructs names as f"{prefix}_{name}".
        # Strip a trailing underscore from the caller-supplied prefix so
        # that "mcp__server" and "mcp__server_" both produce the same
        # predictable result and do not create a double underscore.
        normalized = prefix.rstrip("_")
        function_toolset = PrefixedToolset(function_toolset, prefix=normalized)

    filtered = FilteredToolset(
        function_toolset,
        filter_func=_filter_by_allowlist(policy),
    )
    return ApprovalRequiredToolset(
        filtered,
        approval_required_func=_approval_predicate(policy),
    )


def create_combined_policy_toolset(
    *toolsets: AbstractToolset[Any],
) -> AbstractToolset[Any]:
    """Combine multiple policy-aware toolsets into one.

    Useful when an agent receives both built-in tools and one or more
    MCP-backed toolsets. The combined toolset preserves the individual
    filters and approval rules of its members.
    """
    return CombinedToolset(list(toolsets))


def verify_mcp_contract(
    tool_name: str,
    input_schema: Any,
    description: str | None,
    expected_sha256: str,
) -> bool:
    """Return True when the live MCP tool contract matches the approved hash.

    Uses the existing ``tool_contract_fingerprint`` so that formatting-only
    description changes do not invalidate a persistent auto-approval.
    """
    actual = tool_contract_fingerprint(tool_name, input_schema, description)
    return actual == expected_sha256


def attach_policy_toolset(
    agent: Agent[Any, Any],
    toolset: AbstractToolset[Any],
) -> None:
    """Register a policy-aware toolset on an existing agent.

    This is a thin convenience for tests and early integration. Later
    Sub-PRs will compose toolsets inside the AgentFactory.
    """
    # pydantic-ai Agents accept additional toolsets via the toolsets parameter
    # at construction time. For an already-built agent we fall back to the
    # public ``_function_toolset`` extension point only when the toolset is a
    # FunctionToolset; otherwise the caller should pass the toolset at
    # construction. This helper is intentionally limited.
    if hasattr(agent, "_function_toolset") and isinstance(
        toolset, FunctionToolset
    ):
        agent._function_toolset.tools.update(toolset.tools)  # type: ignore[attr-defined]
    else:
        raise TypeError(
            "attach_policy_toolset currently supports only FunctionToolset; "
            "pass the toolset to Agent(..., toolsets=[...]) instead."
        )
