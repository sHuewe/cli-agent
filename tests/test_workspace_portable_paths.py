"""Portable workspace names and Windows filename namespace regressions."""

import os
import subprocess
from dataclasses import replace
from pathlib import Path, PureWindowsPath

import pytest

from cli_agent.native.workspace import SecureFileSystem
from cli_agent.platform.execution import resolve_excluded_paths
from cli_agent.platform.os_operations import AllowedPath, Workspace, WorkspaceError
from cli_agent.security.filesystem_security import (
    exact_path_prefix,
    read_bounded_regular_file,
)
from cli_agent.settings.config import McpServerConfig


AMBIGUOUS_NAMES = (
    "report.txt:stream", "dir:stream/report.txt", "report.txt::$DATA",
    "report.txt.", "report.txt ", "dir./report.txt", "dir /report.txt",
    " report.txt", "CON", "nul.txt", "dir/AuX.json", "COM¹.txt",
    "LPT²", "CON .txt", "CONOUT$", "report?.txt", "report\x01.txt",
)


def workspace(root, **kwargs):
    return Workspace.from_directory(
        root, McpServerConfig(name="os", config={"allow_write_files": True}),
        **kwargs,
    )


@pytest.mark.parametrize("name", AMBIGUOUS_NAMES)
async def test_original_spelling_rejected_before_harness_and_primitive_io(tmp_path, name):
    marker = tmp_path / "report.txt"
    marker.write_bytes(b"controller-owned")
    ws = workspace(tmp_path)
    fs = SecureFileSystem(ws)
    with pytest.raises(WorkspaceError):
        ws.resolve_path(name, must_exist=False)
    with pytest.raises(WorkspaceError):
        ws.write_file(name, "changed")
    with pytest.raises(WorkspaceError):
        await fs.write_file(name, "changed")
    with pytest.raises(WorkspaceError):
        await fs.read_file(name)
    with pytest.raises(ValueError, match="Invalid secure file path"):
        read_bounded_regular_file(tmp_path, name, max_bytes=1024)
    assert marker.read_bytes() == b"controller-owned"
    assert list(tmp_path.iterdir()) == [marker]


@pytest.mark.parametrize("path", ["report.txt:stream", "dir./file.txt", "report.txt ", "NUL.txt"])
@pytest.mark.parametrize("field", [
    "protected_paths", "mutation_protected_paths", "allowed_paths",
    "scoped_write_files", "scoped_mkdir_dirs",
])
@pytest.mark.parametrize("absolute", [True, False])
def test_policy_rejects_ambiguous_names_before_canonicalization(tmp_path, path, field, absolute):
    name = tmp_path / path if absolute else Path(path)
    value = AllowedPath(name, "write") if field == "allowed_paths" else name
    with pytest.raises(WorkspaceError):
        workspace(tmp_path, **{field: (value,)})


@pytest.mark.parametrize("name", ["report.txt:stream", "dir./file.txt", "report.txt "])
def test_exclusion_rejects_ambiguous_name(tmp_path, name):
    for value in (Path(name), tmp_path / name):
        with pytest.raises(ValueError, match="Excluded path"):
            resolve_excluded_paths(tmp_path, (value,))


def test_windows_grant_comparison_does_not_conflate_case_variants(tmp_path):
    # PureWindowsPath reproduces the problematic equality on *both* CI OSes.
    # Do not fake the behavior of resolve() or mutate platform globals.
    root = PureWindowsPath("C:/Workspace")
    grant = root / ".cli-agent" / "session-A"
    alien = root / ".cli-agent" / "session-a"
    assert grant == alien
    assert not exact_path_prefix(alien / "data.json", grant)
    assert not exact_path_prefix(PureWindowsPath("C:/workspace/report.txt"), root)
    ws = replace(workspace(tmp_path), allowed_paths=(AllowedPath(grant, "write"),),
                 scoped_write_files=(grant / "data.json",), scoped_mkdir_dirs=(grant,))
    assert ws._matching_allowed_path(grant / "data.json") == AllowedPath(grant, "write")
    assert ws._matching_allowed_path(alien / "data.json") is None
    with pytest.raises(WorkspaceError, match="scoped OS mutation"):
        ws._enforce_scoped_mutation(alien / "data.json", directory=False)
    with pytest.raises(WorkspaceError, match="scoped OS mutation"):
        ws._enforce_scoped_mutation(alien, directory=True)


@pytest.mark.skipif(os.name != "posix", reason="POSIX can create non-portable filenames")
def test_nonportable_entries_not_listed_or_discovered(tmp_path):
    (tmp_path / "report.txt:stream").write_text("private", encoding="utf-8")
    (tmp_path / "directory.").mkdir()
    (tmp_path / "directory." / "inside.txt").write_text("private", encoding="utf-8")
    (tmp_path / "normal file.txt").write_text("visible", encoding="utf-8")
    ws = workspace(tmp_path)
    assert ws.list_files(".") == "file\tnormal file.txt"
    assert [entry.name for entry in ws._safe_walk_files(tmp_path.resolve())] == ["normal file.txt"]


@pytest.mark.skipif(os.name != "nt", reason="Windows alternate data streams")
async def test_windows_alternate_stream_untouched(tmp_path):
    marker = tmp_path / "report.txt"
    marker.write_bytes(b"ordinary bytes")
    stream = str(marker) + ":private"
    try:
        with open(stream, "wb") as target:
            target.write(b"controller-only stream")
    except OSError:
        pytest.skip("Filesystem does not support alternate data streams")
    fs = SecureFileSystem(workspace(tmp_path))
    with pytest.raises(WorkspaceError):
        await fs.read_file("report.txt:private")
    with pytest.raises(WorkspaceError):
        await fs.write_file("report.txt:private", "changed")
    with open(stream, "rb") as source:
        assert source.read() == b"controller-only stream"
    assert marker.read_bytes() == b"ordinary bytes"


@pytest.mark.skipif(os.name != "nt", reason="Windows per-directory case sensitivity")
def test_windows_case_sensitive_directory_keeps_grants_separate(tmp_path):
    root = tmp_path / "case-sensitive"
    root.mkdir()
    result = subprocess.run(
        ["fsutil.exe", "file", "setCaseSensitiveInfo", str(root), "enable"],
        capture_output=True, check=False,
    )
    if result.returncode:
        pytest.skip("Per-directory case sensitivity unavailable on this Windows runner")
    first = root / "Report.txt"
    second = root / "report.txt"
    first.write_bytes(b"allowed")
    second.write_bytes(b"controller-owned")
    assert first.read_bytes() == b"allowed"
    assert not os.path.samefile(first, second)
    ws = workspace(root, scoped_write_files=(first,))
    with pytest.raises(WorkspaceError, match="scoped OS mutation"):
        ws.write_file(second.name, "changed")
    assert second.read_bytes() == b"controller-owned"
    ws.write_file(first.name, "permitted")
    assert first.read_bytes() == b"permitted"
