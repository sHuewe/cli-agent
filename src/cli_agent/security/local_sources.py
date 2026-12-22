"""Resolve user-selected local Knowledge paths without initiating Windows UNC I/O.

This is a product path policy, not an OS egress firewall. POSIX mounts and
concurrent host-side changes remain deployment concerns.
"""
from __future__ import annotations

import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
from typing import Callable

from cli_agent.security.filesystem_security import (
    path_entry_is_symlink_or_reparse,
    validate_portable_relative_path,
)


def validate_windows_local_spelling(value: str) -> PureWindowsPath:
    """Validate local Windows path grammar without host or filesystem probes."""
    path = PureWindowsPath(value)
    # Check before joining/normalizing: pathlib may otherwise eliminate an
    # ambiguous drive-relative, root-relative or device namespace spelling.
    if value.replace("/", "\\").startswith("\\") or (
        path.drive and (not re.fullmatch(r"[A-Za-z]:", path.drive) or not path.root)
    ):
        raise ValueError("Knowledge paths must use local Windows drives; UNC, device and drive-relative paths are not allowed.")
    for component in path.parts[1:] if path.anchor else path.parts:
        if component not in {".", ".."}:
            validate_portable_relative_path(component)
    return path


def _windows_drive_type(anchor: str) -> int:
    import ctypes
    from ctypes import wintypes

    get_drive_type = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
    get_drive_type.argtypes = [wintypes.LPCWSTR]
    get_drive_type.restype = wintypes.UINT
    return int(get_drive_type(anchor))


def _bounded_windows_local_path(
    value: str, *, base: str, drive_type: Callable[[str], int],
    is_reparse: Callable[[str], bool],
) -> PureWindowsPath:
    """Pure Windows path grammar with injectable host probes for both CI OSes."""
    path = validate_windows_local_spelling(value)
    if not path.is_absolute():
        root = validate_windows_local_spelling(base)
        if not root.is_absolute():
            raise ValueError("Knowledge base directory must be absolute.")
        path = root / path
    path = PureWindowsPath(ntpath.normpath(str(path)))
    # GetDriveTypeW identifies mapped network drives before any directory
    # access. Unknown and invalid volumes also fail closed.
    if drive_type(path.anchor) not in {2, 3, 5, 6}:  # local removable/fixed/CD/RAM
        raise ValueError("Knowledge paths must use a local Windows drive, not a network or unknown volume.")
    # Probe ancestors lexically, without following a reparse point. This
    # includes the root itself and rejects junctions before inspecting children.
    for entry in (*reversed(path.parents), path):
        if is_reparse(str(entry)):
            raise ValueError("Knowledge paths must not traverse Windows reparse points.")
    return path


def resolve_local_source(value: str | Path, *, base: Path | None = None) -> Path:
    """Resolve a local Knowledge path. On Windows, validate before any I/O."""
    if os.name != "nt":
        path = Path(value).expanduser()
        if not path.is_absolute() and base is not None:
            path = base / path
        return path.resolve()

    validate_windows_local_spelling(str(value))
    path = Path(value).expanduser()
    validate_windows_local_spelling(str(path))
    # Path.cwd() gets the process working directory, not the configured path.
    # Joining with it is lexical; the drive/ancestor checks happen next.
    if not path.is_absolute():
        directory = Path.cwd() if base is None else base.expanduser()
        validate_windows_local_spelling(str(directory))
        if not directory.is_absolute():
            directory = Path.cwd() / directory
    else:
        directory = path.parent
    checked = _bounded_windows_local_path(
        str(path), base=str(directory), drive_type=_windows_drive_type,
        is_reparse=lambda entry: path_entry_is_symlink_or_reparse(Path(entry)),
    )
    # No Path.resolve()/stat() follows a potentially remote original spelling.
    return Path(checked)


def resolve_knowledge_path(value: str | Path, *, config_file: Path | None, workspace: Path) -> Path:
    """Resolve config-relative Knowledge paths, keeping absolute roots independent."""
    if os.name == "nt":
        validate_windows_local_spelling(str(value))
    path = Path(value).expanduser()
    if os.name == "nt":
        validate_windows_local_spelling(str(path))
    if path.is_absolute():
        return resolve_local_source(path)
    base = resolve_local_source(config_file).parent if config_file is not None else workspace
    return resolve_local_source(path, base=base)
