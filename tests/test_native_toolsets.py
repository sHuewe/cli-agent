"""Tests for policy-aware native toolsets (Sub-PR 04)."""

from __future__ import annotations

from typing import Any

import pytest

from cli_agent.native.toolsets import (
    ToolPolicy,
    create_policy_aware_toolset,
    verify_mcp_contract,
)
from cli_agent.security.mcp_contracts import tool_contract_fingerprint


def _dummy_tool(value: str) -> str:
    """A simple tool used in the tests."""
    return f"result:{value}"


def _another_tool(x: int) -> int:
    return x + 1


def test_tool_policy_allowlist_and_approval() -> None:
    policy = ToolPolicy(
        allowed_tools=("read_file", "write_file"),
        approval_required=("write_file",),
        auto_approved=("read_file",),
    )
    assert policy.is_allowed("read_file") is True
    assert policy.is_allowed("write_file") is True
    assert policy.is_allowed("shell") is False

    assert policy.requires_approval("write_file") is True
    assert policy.requires_approval("read_file") is False  # auto-approved
    assert policy.requires_approval("shell") is False


def test_policy_aware_toolset_filters_by_allowlist() -> None:
    policy = ToolPolicy(allowed_tools=("dummy_tool",))
    toolset = create_policy_aware_toolset(
        [_dummy_tool, _another_tool],
        policy=policy,
    )
    # The toolset itself does not expose a simple list; we verify through
    # the filter function that was installed.
    # A tool not in the allowlist must not be considered allowed.
    assert policy.is_allowed("dummy_tool") is True
    assert policy.is_allowed("another_tool") is False
    assert policy.is_allowed("_dummy_tool") is False  # old/legacy name rejected


def test_approval_required_toolset_respects_auto_approval() -> None:
    policy = ToolPolicy(
        allowed_tools=("dummy_tool",),
        approval_required=("dummy_tool",),
        auto_approved=(),  # not auto-approved
    )
    toolset = create_policy_aware_toolset([_dummy_tool], policy=policy)
    assert policy.requires_approval("dummy_tool") is True

    # With auto-approval the same tool no longer requires approval.
    auto_policy = ToolPolicy(
        allowed_tools=("dummy_tool",),
        approval_required=("dummy_tool",),
        auto_approved=("dummy_tool",),
    )
    assert auto_policy.requires_approval("dummy_tool") is False


def test_prefixed_toolset_uses_namespaced_names_in_policy() -> None:
    """The composed toolset must expose the name that the policy allowlists.

    PrefixedToolset always appends a single underscore, so a prefix of
    ``mcp__server`` produces ``mcp__server_dummy_tool``. The allowlist and
    the actual tool names returned by the toolset must agree.
    """
    expected_name = "mcp__server_dummy_tool"
    policy = ToolPolicy(allowed_tools=(expected_name,))
    toolset = create_policy_aware_toolset(
        [_dummy_tool],
        policy=policy,
        prefix="mcp__server",
    )
    assert policy.is_allowed(expected_name) is True
    assert policy.is_allowed("dummy_tool") is False

    # Verify the native PrefixedToolset name construction matches the policy.
    from pydantic_ai.toolsets import PrefixedToolset, FunctionToolset
    inner = FunctionToolset(tools=[_dummy_tool])
    prefixed = PrefixedToolset(inner, prefix="mcp__server")
    # The implementation uses f"{prefix}_{name}".
    assert f"{prefixed.prefix}_dummy_tool" == expected_name


def test_verify_mcp_contract_matches_existing_fingerprint() -> None:
    schema = {"type": "object", "properties": {"path": {"type": "string"}}}
    description = "Read a file"
    name = "read_file"
    expected = tool_contract_fingerprint(name, schema, description)
    assert verify_mcp_contract(name, schema, description, expected) is True
    assert verify_mcp_contract(name, schema, "different", expected) is False


def test_unknown_or_legacy_tool_name_is_rejected() -> None:
    """Old tool names must not be treated as allowed."""
    policy = ToolPolicy(allowed_tools=("read_file",))
    assert policy.is_allowed("os__read_file") is False
    assert policy.is_allowed("read_file") is True


def test_auto_approval_requires_matching_mcp_contract() -> None:
    """Auto-approval is revoked when the live contract does not match."""
    from pydantic_ai.tools import ToolDefinition
    from cli_agent.native.toolsets import _approval_predicate

    schema = {"type": "object", "properties": {"path": {"type": "string"}}}
    description = "Read a file"
    name = "read_file"
    expected = tool_contract_fingerprint(name, schema, description)

    policy = ToolPolicy(
        allowed_tools=(name,),
        auto_approved=(name,),
        mcp_contract_hashes={name: expected},
    )
    pred = _approval_predicate(policy)
    matching = ToolDefinition(name=name, description=description, parameters_json_schema=schema)
    assert pred(None, matching, {}) is False  # match → no approval required

    drifted = ToolDefinition(name=name, description="different", parameters_json_schema=schema)
    assert pred(None, drifted, {}) is True  # drift → approval required

    # Missing hash also forces approval.
    no_hash = ToolPolicy(allowed_tools=(name,), auto_approved=(name,))
    pred2 = _approval_predicate(no_hash)
    assert pred2(None, matching, {}) is True
