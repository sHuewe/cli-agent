"""Harness FileSystem with cli-agent workspace policy.

This module prefers the native ``FileSystem`` capability over the legacy
OS MCP for compatible file operations. It registers only explicitly
allowed tools, maps the workspace scope (none/read/write) onto the native
read-only flag, and applies denied / read-only patterns for sensitive
files. No shell and no Coder bundle are registered.
"""

from __future__ import annotations

from pathlib import Path

from pydantic_ai_harness.file_system import (
    FILE_SYSTEM_TOOL_NAMES,
    READ_ONLY_TOOL_NAMES,
    FileSystem,
)

from cli_agent.platform.workspace_access import normalize_workspace_access

# Native tool names that are safe to expose. Shell-like or unrestricted
# tools are never included.
_ALLOWED_NATIVE_TOOLS: frozenset[str] = frozenset(FILE_SYSTEM_TOOL_NAMES)

# Patterns that must never be readable or writable, matching the existing
# sensitive-file contract. The native defaults already cover .git and .env;
# we extend them with additional cli-agent sensitive names.
_EXTRA_DENIED_PATTERNS: tuple[str, ...] = (
    "**/.cli-agent/**",
    "**/admin_config.toml",
    "**/*.pem",
    "**/*.key",
    "**/id_rsa",
    "**/id_ed25519",
)


class WorkspaceFileSystemPolicy:
    """Effective workspace policy for one FileSystem instance.

    Parameters
    ----------
    scope:
        ``none``, ``read`` or ``write``. ``none`` registers no tools.
    root:
        Workspace root directory. Must be an absolute path when scope is
        not ``none``.
    allowed_tools:
        Explicit subset of native tool names. When omitted, the default
        set for the scope is used.
    extra_denied:
        Additional glob patterns that are always denied.
    """

    def __init__(
        self,
        *,
        scope: str = "none",
        root: Path | str | None = None,
        allowed_tools: tuple[str, ...] | None = None,
        extra_denied: tuple[str, ...] = (),
    ) -> None:
        self.scope = normalize_workspace_access(scope)
        self.root = Path(root).resolve() if root is not None else None
        self.extra_denied = extra_denied
        if allowed_tools is None:
            if self.scope == "none":
                self.allowed_tools: tuple[str, ...] = ()
            elif self.scope == "read":
                self.allowed_tools = tuple(sorted(READ_ONLY_TOOL_NAMES))
            else:
                self.allowed_tools = tuple(sorted(_ALLOWED_NATIVE_TOOLS))
        else:
            unknown = set(allowed_tools) - _ALLOWED_NATIVE_TOOLS
            if unknown:
                raise ValueError(
                    f"Unknown or disallowed FileSystem tools: {sorted(unknown)}"
                )
            if self.scope == "read":
                write_tools = set(allowed_tools) - READ_ONLY_TOOL_NAMES
                if write_tools:
                    raise ValueError(
                        f"Write tools not permitted in read scope: {sorted(write_tools)}"
                    )
            self.allowed_tools = tuple(sorted(set(allowed_tools)))

    def denied_patterns(self) -> tuple[str, ...]:
        """Return the combined denied patterns."""
        return _EXTRA_DENIED_PATTERNS + self.extra_denied


def create_workspace_filesystem(
    policy: WorkspaceFileSystemPolicy,
) -> FileSystem | None:
    """Return a native FileSystem configured from the workspace policy.

    Returns ``None`` when the scope is ``none`` so that no file tools are
    registered. Otherwise returns a ``FileSystem`` with the effective
    allowlist, read-only flag and denied patterns.
    """
    if policy.scope == "none" or not policy.allowed_tools:
        return None
    if policy.root is None:
        raise ValueError("Workspace root is required when scope is not 'none'.")

    return FileSystem(
        root_dir=policy.root,
        tools=policy.allowed_tools,
        read_only=policy.scope == "read",
        denied_patterns=policy.denied_patterns(),
        # Keep native defaults for .git / .env and add our extras via denied.
        max_read_chars=50_000,
        max_read_lines=2_000,
    )
