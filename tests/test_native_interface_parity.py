"""Tests for public interface parity (Sub-PR 13)."""

from __future__ import annotations

from cli_agent.native.interface_parity import (
    InterfaceParity,
    NATIVE_TOOL_CATALOG,
)


def test_native_catalog_has_no_legacy_aliases() -> None:
    for name in NATIVE_TOOL_CATALOG:
        assert not name.startswith("os__")
        assert not name.startswith("agent__")


def test_parity_accepts_native_names() -> None:
    parity = InterfaceParity()
    report = parity.check(["read_file", "write_file", "list_directory"])
    assert report.passed is True
    assert set(report.migrated_tools) == {"read_file", "write_file", "list_directory"}
    assert report.violations == []


def test_parity_rejects_legacy_aliases() -> None:
    parity = InterfaceParity()
    report = parity.check(["os__read_file", "agent__start_sub_run"])
    assert report.passed is False
    assert any("Legacy alias" in v for v in report.violations)


def test_parity_rejects_unknown_names() -> None:
    parity = InterfaceParity()
    report = parity.check(["shell", "execute"])
    assert report.passed is False
    assert any("Unknown tool name" in v for v in report.violations)


def test_surfaces_cover_all_product_interfaces() -> None:
    parity = InterfaceParity()
    surfaces = parity.surfaces()
    for required in ("cli", "web_ui", "sdk", "ag_ui", "a2a", "flows"):
        assert required in surfaces


def test_default_contracts_include_approval_and_flow() -> None:
    parity = InterfaceParity()
    names = {c.name for c in parity.contracts}
    assert "approval" in names
    assert "flow" in names
    flow = next(c for c in parity.contracts if c.name == "flow")
    assert "checkpoint" in flow.invariants
    assert "foreach" in flow.invariants
    assert flow.tool_names_migrated is True


def test_effective_tools_include_mcp_names() -> None:
    """Namespaced MCP tools must be accepted when supplied as effective tools."""
    parity = InterfaceParity(effective_tools={"mcp__server_read_file"})
    report = parity.check(["mcp__server_read_file", "read_file"])
    assert report.passed is True
    assert "mcp__server_read_file" in report.migrated_tools


def test_legacy_alias_rejected_even_in_effective_tools() -> None:
    """A caller cannot whitelist a legacy alias via effective_tools."""
    parity = InterfaceParity(effective_tools={"os__read_file"})
    report = parity.check(["os__read_file"])
    assert report.passed is False
    assert any("Legacy alias" in v for v in report.violations)
