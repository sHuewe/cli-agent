"""Knowledge source path policy tests run on both platforms."""
from pathlib import Path, PureWindowsPath
import os

import pytest

from cli_agent.security.local_sources import (
    _bounded_windows_local_path,
    resolve_local_source,
    resolve_knowledge_path,
)


@pytest.mark.parametrize("value", [
    r"\\server\share\okf", "//server/share/okf",
    r"\\?\UNC\server\share\okf", r"\\?\C:\okf", r"\\.\PhysicalDrive0",
    r"\rooted", "C:relative", r"C:\okf\NUL", r"C:\okf\file:stream",
    r"C:\okf\trailing.\index.md",
])
def test_windows_forbidden_spelling_rejected_before_probes(value):
    def no_probe(_path):
        pytest.fail("Forbidden spelling must not reach drive or filesystem probes")
    with pytest.raises(ValueError):
        _bounded_windows_local_path(value, base=r"C:\base", drive_type=no_probe, is_reparse=no_probe)


@pytest.mark.parametrize("volume", [0, 1, 4])
def test_mapped_or_unknown_windows_drive_rejected_before_path_access(volume):
    probes = []
    def probe(anchor):
        probes.append(anchor)
        return volume
    def no_access(_path):
        pytest.fail("Nonlocal drive must not be accessed")
    with pytest.raises(ValueError, match="local Windows drive"):
        _bounded_windows_local_path(r"Z:\knowledge", base=r"C:\base",
                                    drive_type=probe, is_reparse=no_access)
    assert probes == ["Z:\\"]


def test_reparse_ancestor_rejected_before_child_access():
    probes = []
    def reparse(path):
        probes.append(path)
        if path == r"C:\junction":
            return True
        if path.startswith("C:\\junction\\"):
            pytest.fail("Must not inspect children of a reparse point")
        return False
    with pytest.raises(ValueError, match="symlinks or Windows reparse points"):
        _bounded_windows_local_path(r"C:\junction\kb\index.md", base=r"C:\base",
                                    drive_type=lambda _: 3, is_reparse=reparse)
    assert probes == ["C:\\", r"C:\junction"]


def test_relative_local_windows_path_can_select_outside_workspace():
    probes = []
    result = _bounded_windows_local_path(r"..\knowledge", base=r"C:\projects\workspace",
                                         drive_type=lambda _: 3,
                                         is_reparse=lambda entry: probes.append(entry) or False)
    assert result == PureWindowsPath(r"C:\projects\knowledge")
    assert probes[-1] == r"C:\projects\knowledge"


def test_relative_path_on_remote_base_rejected_before_path_probes():
    def no_access(_path):
        pytest.fail("Remote base must not be accessed")
    with pytest.raises(ValueError):
        _bounded_windows_local_path("kb", base=r"\\server\share",
                                    drive_type=no_access, is_reparse=no_access)


def test_native_local_knowledge_resolution(tmp_path):
    base = tmp_path / "workspace"
    base.mkdir()
    target = tmp_path / "knowledge"
    target.mkdir()
    assert resolve_knowledge_path("../knowledge", config_file=None, workspace=base) == target
    assert resolve_local_source(target) == target


@pytest.mark.skipif(os.name != "nt", reason="Native Win32 drive query")
def test_native_windows_unc_rejected_without_resolver(monkeypatch):
    def no_access(*_args, **_kwargs):
        pytest.fail("Do not resolve or inspect a forbidden path")
    monkeypatch.setattr(Path, "resolve", no_access)
    monkeypatch.setattr(Path, "stat", no_access)
    with pytest.raises(ValueError, match="local Windows drives"):
        resolve_local_source(r"\\server\share\okf")


@pytest.mark.skipif(os.name != "nt", reason="Native Windows root-selection integration")
def test_mapped_drive_rejected_before_path_access(monkeypatch):
    from cli_agent.security import local_sources
    monkeypatch.setattr(local_sources, "_windows_drive_type", lambda anchor: 4)
    def no_access(*_args):
        pytest.fail("No metadata lookup on a remote drive")
    monkeypatch.setattr(local_sources, "path_entry_is_symlink_or_reparse", no_access)
    with pytest.raises(ValueError, match="network or unknown"):
        resolve_local_source(r"Z:\knowledge")


def test_okf_does_not_follow_encoded_windows_network_link(tmp_path):
    from cli_agent.okf_mcp_server.repository import OkfRepository
    (tmp_path / "index.md").write_text(
        "# Index\n[remote](%5C%5Cserver%5Cshare%5Cindex.md)\n", encoding="utf-8",
    )
    result = OkfRepository.from_directory(tmp_path).knowledge_index()
    assert result["internal_links"] == []
