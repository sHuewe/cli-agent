import os
from pathlib import Path

import pytest
from pydantic_ai import ModelRetry

from cli_agent.native.workspace import SecureFileSystem
from cli_agent.platform.os_operations import Workspace, WorkspaceError
from cli_agent.settings.config import McpServerConfig


def filesystem(root: Path, *, write=False, **kwargs):
    config = McpServerConfig(name="os", config={"allow_write_files": write})
    return SecureFileSystem(Workspace.from_directory(root, config, **kwargs))


async def test_real_native_workspace_algorithms(tmp_path):
    fs = filesystem(tmp_path, write=True)
    await fs.create_directory("src")
    assert "Wrote" in await fs.write_file("src/test.txt", "hello\nworld")
    assert "world" in await fs.read_file("src/test.txt", offset=2, limit=1)
    assert "hello" not in await fs.read_file("src/test.txt", offset=2, limit=1)
    assert "src/test.txt" in await fs.list_directory("src")


async def test_native_scope_and_protected_entries(tmp_path):
    (tmp_path / ".env").write_text("SECRET")
    (tmp_path / "excluded.txt").write_text("EXCLUDED")
    (tmp_path / "ok.txt").write_text("OK")
    fs = filesystem(tmp_path, write=True,
                    protected_paths=(tmp_path / "excluded.txt",),
                    scoped_write_files=(tmp_path / "ok.txt",),
                    scoped_mkdir_dirs=(tmp_path / "allowed-dir",))
    for path in (".env", "excluded.txt", "../excluded.txt", str(tmp_path / "ok.txt")):
        with pytest.raises(Exception):
            await fs.read_file(path)
        with pytest.raises(Exception):
            await fs.write_file(path, "bad")
    listing = await fs.list_directory(".")
    assert "excluded.txt" not in listing and ".env" not in listing
    with pytest.raises(Exception):
        await fs.create_directory("not-allowed")
    await fs.create_directory("allowed-dir")
    await fs.write_file("ok.txt", "changed")
    assert (tmp_path / "ok.txt").read_text() == "changed"


async def test_native_hardlink_symlink_and_read_only(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    original = tmp_path / "outside.txt"
    original.write_text("protected")
    try:
        os.link(original, root / "hard.txt")
        (root / "link.txt").symlink_to(original)
    except OSError:
        pytest.skip("links unsupported")
    fs = filesystem(root, write=True)
    for name in ("hard.txt", "link.txt"):
        with pytest.raises(Exception):
            await fs.read_file(name)
        with pytest.raises(Exception):
            await fs.write_file(name, "bad")
    assert original.read_text() == "protected"
    readonly = filesystem(root)
    with pytest.raises(Exception):
        await readonly.write_file("new.txt", "bad")
    with pytest.raises(Exception):
        await readonly.create_directory("folder")
    assert not (root / "new.txt").exists()
    assert not (root / "folder").exists()



@pytest.mark.parametrize("mode", ["denied-parent", "all-granted", "existing-parent", "unscoped"])
async def test_mkdir_authorizes_every_new_parent_before_mutation(tmp_path, mode):
    parent = tmp_path / "parent"
    leaf = parent / "leaf"
    if mode == "existing-parent":
        parent.mkdir()
    scope = None if mode == "unscoped" else (parent, leaf) if mode == "all-granted" else (leaf,)
    fs = filesystem(tmp_path, write=True, scoped_mkdir_dirs=scope)
    if mode == "denied-parent":
        with pytest.raises(Exception):
            await fs.create_directory("parent/leaf")
        assert not parent.exists()
    else:
        await fs.create_directory("parent/leaf")
        assert leaf.is_dir()


@pytest.mark.parametrize("operation,args,primitive", [
    ("read_file", ("marker.txt",), "read_bytes"),
    ("list_directory", (".",), "list_dir"),
    ("write_file", ("marker.txt", "modified"), "write_bytes"),
    ("edit_file", ("marker.txt", "workspace-marker", "modified"), "write_bytes"),
    ("create_directory", ("new-dir",), "make_dir"),
])
async def test_harness_operations_cannot_fallback_when_injected_backend_denies(
    tmp_path, monkeypatch, operation, args, primitive,
):
    """Exercise actual Harness algorithms against the selected backend."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    host = tmp_path / "host"
    host.mkdir()
    (workspace / "marker.txt").write_text("workspace-marker", encoding="utf-8")
    (host / "marker.txt").write_text("HOST-ONLY-MARKER", encoding="utf-8")
    monkeypatch.chdir(host)
    fs = filesystem(workspace, write=True)
    observed = []

    async def deny(*args, **kwargs):
        observed.append((args, kwargs))
        raise PermissionError("synthetic backend denial")

    monkeypatch.setattr(fs.backend, primitive, deny)
    with pytest.raises(ModelRetry, match="synthetic backend denial"):
        await getattr(fs, operation)(*args)
    assert len(observed) == 1
    assert (workspace / "marker.txt").read_text() == "workspace-marker"
    assert (host / "marker.txt").read_text() == "HOST-ONLY-MARKER"
    assert not (workspace / "new-dir").exists()
    assert not (host / "new-dir").exists()


async def test_hardlink_is_denied_independently_of_symlink_support(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-marker", encoding="utf-8")
    # Both Linux and the Windows CI NTFS volume support hardlinks. Do not
    # skip because a separate symlink operation requires extra privileges.
    os.link(outside, root / "alias.txt")
    fs = filesystem(root, write=True)
    with pytest.raises((PermissionError, WorkspaceError, OSError, ModelRetry)):
        await fs.read_file("alias.txt")
    with pytest.raises((PermissionError, WorkspaceError, OSError, ModelRetry)):
        await fs.write_file("alias.txt", "bad")
    assert outside.read_text() == "outside-marker"


@pytest.mark.skipif(os.name != "nt", reason="Windows junction contract")
async def test_native_filesystem_windows_junction_is_not_a_workspace_directory(tmp_path):
    import subprocess
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "marker.txt").write_text("outside-marker", encoding="utf-8")
    junction = root / "junction"
    # Junctions do not depend on Developer Mode or the symlink privilege.
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                   check=True, capture_output=True)
    try:
        fs = filesystem(root, write=True)
        for method, args in (
            (fs.read_file, ("junction/marker.txt",)),
            (fs.list_directory, ("junction",)),
            (fs.write_file, ("junction/marker.txt", "bad")),
            (fs.create_directory, ("junction/new-dir",)),
        ):
            with pytest.raises((PermissionError, WorkspaceError, OSError, ValueError, ModelRetry)):
                await method(*args)
        assert (outside / "marker.txt").read_text() == "outside-marker"
        assert not (outside / "new-dir").exists()
    finally:
        os.rmdir(junction)


async def test_product_listing_keeps_format_and_native_result_limit(tmp_path):
    fs = filesystem(tmp_path, protected_paths=(tmp_path / "excluded.txt",))
    (tmp_path / "folder").mkdir()
    for name in ("b.txt", "a.txt", ".env", "excluded.txt"):
        (tmp_path / name).write_text("content", encoding="utf-8")
    fs.filesystem.max_list_results = 2
    assert (await fs.list_files(".")).splitlines() == [
        "directory\tfolder", "file\ta.txt", "[... truncated at 2 entries]",
    ]
    with pytest.raises(Exception):
        await fs.list_files("../")
