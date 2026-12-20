import os
from pathlib import Path

import pytest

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
