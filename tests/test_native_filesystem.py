"""Tests for the workspace-scoped native FileSystem (Sub-PR 06)."""

from __future__ import annotations

from pathlib import Path

import pytest

from cli_agent.native.filesystem import (
    WorkspaceFileSystemPolicy,
    create_workspace_filesystem,
)


def test_none_scope_registers_no_tools(tmp_path: Path) -> None:
    policy = WorkspaceFileSystemPolicy(scope="none", root=tmp_path)
    fs = create_workspace_filesystem(policy)
    assert fs is None


def test_read_scope_excludes_write_tools(tmp_path: Path) -> None:
    policy = WorkspaceFileSystemPolicy(scope="read", root=tmp_path)
    fs = create_workspace_filesystem(policy)
    assert fs is not None
    assert "write_file" not in policy.allowed_tools
    assert "read_file" in policy.allowed_tools
    assert fs.read_only is True


def test_write_scope_includes_write_tools(tmp_path: Path) -> None:
    policy = WorkspaceFileSystemPolicy(scope="write", root=tmp_path)
    fs = create_workspace_filesystem(policy)
    assert fs is not None
    assert "write_file" in policy.allowed_tools
    assert "edit_file" in policy.allowed_tools
    assert fs.read_only is False


def test_explicit_allowlist_is_respected(tmp_path: Path) -> None:
    policy = WorkspaceFileSystemPolicy(
        scope="write",
        root=tmp_path,
        allowed_tools=("read_file", "list_directory"),
    )
    assert policy.allowed_tools == ("list_directory", "read_file")
    fs = create_workspace_filesystem(policy)
    assert fs is not None
    assert set(policy.allowed_tools) == {"read_file", "list_directory"}


def test_unknown_tool_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unknown or disallowed"):
        WorkspaceFileSystemPolicy(
            scope="write",
            root=tmp_path,
            allowed_tools=("shell",),
        )


def test_write_tool_rejected_in_read_scope(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Write tools not permitted"):
        WorkspaceFileSystemPolicy(
            scope="read",
            root=tmp_path,
            allowed_tools=("write_file",),
        )


def test_denied_patterns_include_sensitive_files(tmp_path: Path) -> None:
    policy = WorkspaceFileSystemPolicy(scope="read", root=tmp_path)
    denied = policy.denied_patterns()
    assert any(".cli-agent" in p for p in denied)
    assert any("admin_config.toml" in p for p in denied)


def test_native_tool_names_are_used(tmp_path: Path) -> None:
    """No legacy os__ aliases are produced."""
    policy = WorkspaceFileSystemPolicy(scope="write", root=tmp_path)
    for name in policy.allowed_tools:
        assert not name.startswith("os__")
