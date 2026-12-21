from __future__ import annotations

import pytest
from pathlib import Path

from cli_agent.platform import os_operations, workspace_io, workspace_atomic_write

from cli_agent.settings.config import McpServerConfig
from cli_agent.platform.os_operations import Workspace, WorkspaceError


def _workspace(tmp_path):
    return Workspace.from_directory(
        tmp_path,
        McpServerConfig(
            name="os",
            config={"allow_write_files": True},
        ),
    )


def test_workspace_rejects_windows_root_relative_path(tmp_path: Path) -> None:
    workspace = Workspace.from_directory(
        tmp_path,
        McpServerConfig(name="os"),
    )

    with pytest.raises(WorkspaceError, match="relativ"):
        workspace.resolve_path(r"\\outside.txt", must_exist=False)


def test_list_files_empty_sorted_and_relative(tmp_path):
    workspace = _workspace(tmp_path)
    assert workspace.list_files(".") == "(Ordner ist leer)"
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "z.txt").write_text("z")
    (tmp_path / "nested" / "A.txt").write_text("a")
    (tmp_path / "nested" / "folder").mkdir()
    assert workspace.list_files("nested").splitlines() == [
        "directory\tnested/folder", "file\tnested/A.txt", "file\tnested/z.txt",
    ]


def test_copy_overwrite_and_delete(tmp_path):
    workspace = _workspace(tmp_path)
    source = tmp_path / "source.txt"
    source.write_bytes(b"original\r\n")
    assert "copied.txt" in workspace.copy_file("source.txt", "copied.txt")
    assert (tmp_path / "copied.txt").read_bytes() == source.read_bytes()
    source.write_bytes(b"changed\n")
    workspace.copy_file("source.txt", "copied.txt")
    assert (tmp_path / "copied.txt").read_bytes() == b"changed\n"
    assert "copied.txt" in workspace.delete_file("copied.txt")
    assert not (tmp_path / "copied.txt").exists()
    assert source.exists()


def test_make_nested_directory_is_idempotent(tmp_path):
    workspace = _workspace(tmp_path)
    assert "Ordner erstellt" in workspace.make_directory("one/two")
    (tmp_path / "one/two/keep.txt").write_text("keep")
    assert "existiert bereits" in workspace.make_directory("one/two")
    assert (tmp_path / "one/two/keep.txt").read_text() == "keep"


@pytest.mark.parametrize("operation,args", [
    ("list_files", ("file.txt",)), ("read_file", ("folder",)),
    ("delete_file", ("folder",)), ("copy_file", ("folder", "copy.txt")),
    ("copy_file", ("file.txt", "folder")), ("write_file", ("folder", "text")),
    ("make_directory", ("file.txt",)),
])
def test_operations_reject_wrong_path_kind(tmp_path, operation, args):
    (tmp_path / "file.txt").write_text("original")
    (tmp_path / "folder").mkdir()
    with pytest.raises(WorkspaceError, match="kein"):
        getattr(_workspace(tmp_path), operation)(*args)
    assert (tmp_path / "file.txt").read_text() == "original"
    assert (tmp_path / "folder").is_dir()


@pytest.mark.parametrize("operation,args", [
    ("copy_file", ("file.txt", "missing/copy.txt")),
    ("write_file", ("missing/new.txt", "text")),
])
def test_file_mutations_require_existing_parent(tmp_path, operation, args):
    (tmp_path / "file.txt").write_text("original")
    with pytest.raises(WorkspaceError, match="Zielordner"):
        getattr(_workspace(tmp_path), operation)(*args)
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("path", ["", "  ", None])
def test_workspace_rejects_empty_paths(tmp_path, path):
    with pytest.raises(WorkspaceError, match="empty"):
        _workspace(tmp_path).resolve_path(path)


def test_missing_workspace_is_rejected(tmp_path):
    with pytest.raises(WorkspaceError, match="workspace does not exist"):
        _workspace(tmp_path / "missing")


def test_symlink_escape_is_rejected_for_reads_and_writes(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("original")
    (root / "link.txt").symlink_to(outside)
    workspace = _workspace(root)
    with pytest.raises(WorkspaceError, match="outside the"):
        workspace.read_file("link.txt")
    with pytest.raises(WorkspaceError, match="outside the"):
        workspace.write_file("link.txt", "changed")
    assert outside.read_text() == "original"


def test_empty_and_invalid_utf8_files(tmp_path):
    path = tmp_path / "text.txt"
    path.write_bytes(b"")
    assert _workspace(tmp_path).read_file(path.name) == "(Empty file)"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(WorkspaceError, match="UTF-8"):
        _workspace(tmp_path).read_file(path.name)


def test_write_preserves_cr_line_endings(tmp_path):
    path = tmp_path / "text.txt"
    path.write_bytes(b"one\rtwo\r")
    _workspace(tmp_path).write_file(path.name, "one\nchanged\n")
    assert path.read_bytes() == b"one\rchanged\r"


@pytest.mark.parametrize("operation,args,target,method,message", [
    ("read_file", ("file.txt",), workspace_io, "read_bounded_regular_file", "gelesen"),
    ("write_file", ("file.txt", "replacement"), workspace_io, "atomic_write", "geschrieben"),
    ("delete_file", ("file.txt",), Path, "unlink", "deleted"),
    ("copy_file", ("file.txt", "copy.txt"), os_operations.shutil, "copy2", "kopiert"),
    ("make_directory", ("new",), Path, "mkdir", "erstellt"),
    ("read_file", ("file.txt",), os_operations, "regular_file_has_multiple_links", "File metadata"),
])
def test_io_failures_are_workspace_errors(tmp_path, monkeypatch, operation, args, target, method, message):
    path = tmp_path / "file.txt"
    path.write_bytes(b"original")

    def denied(*args, **kwargs):
        raise PermissionError("access denied")

    with monkeypatch.context() as patch:
        patch.setattr(target, method, denied)
        with pytest.raises(WorkspaceError, match=message):
            getattr(_workspace(tmp_path), operation)(*args)
    assert path.read_bytes() == b"original"


def test_write_file_preserves_lf_line_endings(tmp_path) -> None:
    file_path = tmp_path / "Example.java"
    file_path.write_bytes(b"line1\nline2\n")
    workspace = _workspace(tmp_path)
    workspace.write_file("Example.java", "line1\nchanged\n")
    assert file_path.read_bytes() == b"line1\nchanged\n"


def test_write_file_preserves_crlf_line_endings(tmp_path) -> None:
    file_path = tmp_path / "Example.java"
    file_path.write_bytes(b"line1\r\nline2\r\n")
    workspace = _workspace(tmp_path)
    workspace.write_file("Example.java", "line1\nchanged\n")
    assert file_path.read_bytes() == b"line1\r\nchanged\r\n"


def test_write_file_prefers_dominant_lf_in_mixed_file(tmp_path) -> None:
    file_path = tmp_path / "Example.java"
    file_path.write_bytes(b"line1\nline2\nline3\r\n")
    workspace = _workspace(tmp_path)
    workspace.write_file("Example.java", "line1\nchanged\nline3\n")
    assert file_path.read_bytes() == b"line1\nchanged\nline3\n"


def test_write_file_prefers_dominant_crlf_in_mixed_file(tmp_path) -> None:
    file_path = tmp_path / "Example.java"
    file_path.write_bytes(b"line1\r\nline2\r\nline3\n")
    workspace = _workspace(tmp_path)
    workspace.write_file("Example.java", "line1\nchanged\nline3\n")
    assert file_path.read_bytes() == b"line1\r\nchanged\r\nline3\r\n"


def test_write_file_prefers_lf_on_mixed_line_ending_tie(tmp_path) -> None:
    file_path = tmp_path / "Example.java"
    file_path.write_bytes(b"line1\nline2\r\n")
    workspace = _workspace(tmp_path)
    workspace.write_file("Example.java", "line1\nchanged\n")
    assert file_path.read_bytes() == b"line1\nchanged\n"


def test_write_file_uses_lf_for_new_files(tmp_path) -> None:
    workspace = _workspace(tmp_path)
    workspace.write_file("Example.java", "line1\r\nline2\r\n")
    assert (tmp_path / "Example.java").read_bytes() == b"line1\nline2\n"


@pytest.mark.parametrize("filename", [".env", ".env.production", "credentials.json", "server.pem"])
def test_read_file_rejects_sensitive_files(tmp_path, filename) -> None:
    (tmp_path / filename).write_text("secret", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="credential or"):
        _workspace(tmp_path).read_file(filename)


def test_read_file_rejects_oversized_text(tmp_path) -> None:
    (tmp_path / "large.txt").write_text("x" * 1_000_001, encoding="utf-8")
    with pytest.raises(WorkspaceError, match="read limit of"):
        _workspace(tmp_path).read_file("large.txt")


@pytest.mark.parametrize(
    "filename",
    [
        "main.go",
        "index.jsx",
        "module.mjs",
        "component.vue",
        "app.php",
        "task.rb",
        "lib.rs",
        "Program.cs",
        "script.ps1",
        "schema.graphql",
        "deployment.tf",
        "styles.scss",
        "README.adoc",
        "data.tsv",
        ".editorconfig",
        ".dockerignore",
        "Makefile",
    ],
)
def test_read_file_accepts_common_text_file_types(tmp_path, filename) -> None:
    (tmp_path / filename).write_text("readable content", encoding="utf-8")

    assert _workspace(tmp_path).read_file(filename) == "readable content"


def test_read_file_still_rejects_unknown_file_types(tmp_path) -> None:
    (tmp_path / "artifact.unknown").write_text("text content", encoding="utf-8")

    with pytest.raises(WorkspaceError, match="Dateityp"):
        _workspace(tmp_path).read_file("artifact.unknown")


def test_copy_file_rejects_sensitive_source(tmp_path) -> None:
    (tmp_path / "credentials.json").write_text("secret", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="credential or"):
        _workspace(tmp_path).copy_file("credentials.json", "copy.txt")


@pytest.mark.parametrize("relative_path", [".git/config", ".cli-agent/history.json", "service.log"])
def test_read_file_rejects_sensitive_project_artifacts(tmp_path, relative_path) -> None:
    file_path = tmp_path / relative_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text("sensitive", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="credential or"):
        _workspace(tmp_path).read_file(relative_path)


@pytest.mark.parametrize("path", [r"C:\\outside.txt", r"D:relative.txt"])
def test_workspace_rejects_windows_drive_paths(tmp_path, path: str) -> None:
    with pytest.raises(WorkspaceError, match="relativ"):
        _workspace(tmp_path).read_file(path)


@pytest.mark.parametrize("relative_path", [".env", ".env.local", ".git/config", ".cli-agent/history.json", "server.pem", "service.log"])
def test_write_file_rejects_sensitive_destinations(tmp_path, relative_path) -> None:
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with pytest.raises(WorkspaceError, match="Modifying protected workspace files is not allowed"):
        _workspace(tmp_path).write_file(relative_path, "replacement")
    assert not path.exists()


@pytest.mark.parametrize("relative_path", [".env", ".git/HEAD", ".cli-agent/history.json", "service.log"])
def test_delete_file_rejects_sensitive_files(tmp_path, relative_path) -> None:
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("original", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="Modifying protected workspace files is not allowed"):
        _workspace(tmp_path).delete_file(relative_path)
    assert path.read_text(encoding="utf-8") == "original"


@pytest.mark.parametrize("destination", [".env", ".git/config", ".cli-agent/result.txt", "service.log"])
def test_copy_file_rejects_sensitive_destinations(tmp_path, destination) -> None:
    (tmp_path / "source.txt").write_text("safe", encoding="utf-8")
    path = tmp_path / destination
    path.parent.mkdir(parents=True, exist_ok=True)
    with pytest.raises(WorkspaceError, match="Modifying protected workspace files is not allowed"):
        _workspace(tmp_path).copy_file("source.txt", destination)
    assert not path.exists()


@pytest.mark.parametrize("directory", [".git", ".cli-agent", ".ssh", ".aws"])
def test_make_directory_rejects_sensitive_directories(tmp_path, directory) -> None:
    with pytest.raises(WorkspaceError, match="Modifying protected workspace files is not allowed"):
        _workspace(tmp_path).make_directory(directory)
    assert not (tmp_path / directory).exists()


def test_write_file_rejects_workspace_internal_symlink_alias(tmp_path) -> None:
    target = tmp_path / "important.txt"
    target.write_text("original", encoding="utf-8")
    (tmp_path / "harmless.txt").symlink_to(target)

    with pytest.raises(WorkspaceError, match="Symlinks or junctions are not allowed for this file operation\\."):
        _workspace(tmp_path).write_file("harmless.txt", "changed")

    assert target.read_text(encoding="utf-8") == "original"


def test_delete_file_rejects_workspace_internal_symlink_alias(tmp_path) -> None:
    target = tmp_path / "important.txt"
    target.write_text("original", encoding="utf-8")
    alias = tmp_path / "harmless.txt"
    alias.symlink_to(target)

    with pytest.raises(WorkspaceError, match="Symlinks or junctions are not allowed for this file operation\\."):
        _workspace(tmp_path).delete_file("harmless.txt")

    assert target.read_text(encoding="utf-8") == "original"
    assert alias.is_symlink()


def test_copy_file_rejects_workspace_internal_symlink_source(tmp_path) -> None:
    target = tmp_path / "important.txt"
    target.write_text("secret-content", encoding="utf-8")
    (tmp_path / "harmless.txt").symlink_to(target)

    with pytest.raises(WorkspaceError, match="Symlinks or junctions are not allowed for this file operation\\."):
        _workspace(tmp_path).copy_file("harmless.txt", "copy.txt")

    assert not (tmp_path / "copy.txt").exists()


def test_copy_file_rejects_workspace_internal_symlink_destination(tmp_path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("replacement", encoding="utf-8")
    target = tmp_path / "important.txt"
    target.write_text("original", encoding="utf-8")
    (tmp_path / "harmless.txt").symlink_to(target)

    with pytest.raises(WorkspaceError, match="Symlinks or junctions are not allowed for this file operation\\."):
        _workspace(tmp_path).copy_file("source.txt", "harmless.txt")

    assert target.read_text(encoding="utf-8") == "original"


def test_mutations_reject_symlinked_parent_directory(tmp_path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    alias_dir = tmp_path / "alias"
    alias_dir.symlink_to(real_dir, target_is_directory=True)
    (real_dir / "existing.txt").write_text("original", encoding="utf-8")

    workspace = _workspace(tmp_path)

    with pytest.raises(WorkspaceError, match="Symlinks or junctions are not allowed for this file operation\\."):
        workspace.write_file("alias/new.txt", "new")
    with pytest.raises(WorkspaceError, match="Symlinks or junctions are not allowed for this file operation\\."):
        workspace.delete_file("alias/existing.txt")
    with pytest.raises(WorkspaceError, match="Symlinks or junctions are not allowed for this file operation\\."):
        workspace.make_directory("alias/new-dir")

    assert not (real_dir / "new.txt").exists()
    assert (real_dir / "existing.txt").read_text(encoding="utf-8") == "original"
    assert not (real_dir / "new-dir").exists()


def test_list_files_hides_sensitive_entries(tmp_path) -> None:
    (tmp_path / "visible.txt").write_text("visible", encoding="utf-8")
    (tmp_path / ".env.production").write_text("SECRET=value", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("sensitive", encoding="utf-8")

    listing = _workspace(tmp_path).list_files(".")

    assert "visible.txt" in listing
    assert ".env.production" not in listing
    assert ".git" not in listing


def test_list_files_skips_cyclic_symlink(tmp_path) -> None:
    (tmp_path / "visible.txt").write_text("visible", encoding="utf-8")
    loop = tmp_path / "loop"
    loop.symlink_to("loop")

    listing = _workspace(tmp_path).list_files(".")

    assert "visible.txt" in listing
    assert "loop" not in listing


def test_list_files_hides_internal_symlink(tmp_path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("visible target", encoding="utf-8")
    alias = tmp_path / "alias.txt"
    alias.symlink_to(target.name)

    listing = _workspace(tmp_path).list_files(".")

    assert "target.txt" in listing
    assert "alias.txt" not in listing


def test_list_files_hides_lstat_metadata_error(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "visible.txt").write_text("visible", encoding="utf-8")
    blocked = tmp_path / "blocked.txt"
    blocked.write_text("blocked", encoding="utf-8")

    original_probe = os_operations.path_entry_is_symlink_or_reparse

    def fail_for_blocked(path: Path) -> bool:
        if path == blocked:
            raise PermissionError("metadata denied")
        return original_probe(path)

    monkeypatch.setattr(
        os_operations,
        "path_entry_is_symlink_or_reparse",
        fail_for_blocked,
    )

    listing = _workspace(tmp_path).list_files(".")

    assert "visible.txt" in listing
    assert "blocked.txt" not in listing


def test_list_files_rejects_sensitive_directory(tmp_path) -> None:
    (tmp_path / ".git").mkdir()

    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        _workspace(tmp_path).list_files(".git")


def test_active_workspace_config_is_protected_across_read_operations(tmp_path) -> None:
    config_path = tmp_path / "custom-agent.toml"
    config_path.write_text('Authorization = "secret-sentinel"\n', encoding="utf-8")
    (tmp_path / "normal.toml").write_text('value = "secret-sentinel"\n', encoding="utf-8")
    workspace = Workspace.from_directory(
        tmp_path,
        McpServerConfig(name="os", config={"allow_write_files": True}),
        protected_paths=(config_path,),
    )

    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.read_file("custom-agent.toml")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.file_info("custom-agent.toml")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.search_text("custom-agent.toml", "secret-sentinel")

    found = workspace.find_files(".", "*.toml")
    assert "normal.toml" in found
    assert "custom-agent.toml" not in found

    searched = workspace.search_text(".", "secret-sentinel")
    assert "normal.toml" in searched
    assert "custom-agent.toml" not in searched


def test_active_workspace_config_is_hidden_from_listing_and_copy(tmp_path) -> None:
    config_path = tmp_path / "custom-agent.toml"
    config_path.write_text("secret", encoding="utf-8")
    workspace = Workspace.from_directory(
        tmp_path,
        McpServerConfig(name="os", config={"allow_write_files": True}),
        protected_paths=(config_path,),
    )

    assert "custom-agent.toml" not in workspace.list_files(".")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.copy_file("custom-agent.toml", "copy.toml")
    assert not (tmp_path / "copy.toml").exists()


@pytest.mark.parametrize(
    "operation,args",
    [
        ("write_file", ("custom-agent.toml", "changed")),
        ("delete_file", ("custom-agent.toml",)),
        ("move_file", ("custom-agent.toml", "moved.toml")),
        ("copy_file", ("normal.toml", "custom-agent.toml")),
    ],
)
def test_active_workspace_config_rejects_mutations(tmp_path, operation, args) -> None:
    config_path = tmp_path / "custom-agent.toml"
    config_path.write_text("original", encoding="utf-8")
    (tmp_path / "normal.toml").write_text("normal", encoding="utf-8")
    workspace = Workspace.from_directory(
        tmp_path,
        McpServerConfig(name="os", config={"allow_write_files": True}),
        protected_paths=(config_path,),
    )

    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        getattr(workspace, operation)(*args)

    assert config_path.read_text(encoding="utf-8") == "original"


def test_protected_config_outside_workspace_does_not_affect_workspace(tmp_path) -> None:
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    outside_config = tmp_path / "config.toml"
    outside_config.write_text("outside", encoding="utf-8")
    (workspace_dir / "config.toml").write_text("project file", encoding="utf-8")

    workspace = Workspace.from_directory(
        workspace_dir,
        McpServerConfig(name="os", config={"allow_write_files": True}),
        protected_paths=(outside_config,),
    )

    assert workspace.read_file("config.toml") == "project file"


def test_mutation_protected_path_is_readable_but_not_mutable(tmp_path) -> None:
    protected = tmp_path / "prompt.md"
    protected.write_text("trusted prompt", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("source", encoding="utf-8")
    workspace = Workspace.from_directory(
        tmp_path,
        McpServerConfig(
            name="os",
            config={"allow_write_files": True},
        ),
        mutation_protected_paths=(protected,),
    )

    assert workspace.read_file("prompt.md") == "trusted prompt"

    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.write_file("prompt.md", "changed")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.delete_file("prompt.md")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.copy_file("source.md", "prompt.md")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.move_file("prompt.md", "moved.md")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.move_file("source.md", "prompt.md")

    assert protected.read_text(encoding="utf-8") == "trusted prompt"


def test_protected_directory_is_hidden_and_blocked_recursively(tmp_path) -> None:
    protected_dir = tmp_path / "flow"
    protected_dir.mkdir()
    (protected_dir / "flow.toml").write_text("secret", encoding="utf-8")
    (protected_dir / "prompt.md").write_text("prompt", encoding="utf-8")
    (tmp_path / "visible.txt").write_text("visible", encoding="utf-8")

    workspace = Workspace.from_directory(
        tmp_path,
        McpServerConfig(
            name="os",
            config={"allow_write_files": True},
        ),
        protected_paths=(protected_dir,),
    )

    listing = workspace.list_files(".")
    assert "visible.txt" in listing
    assert "flow" not in listing

    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.list_files("flow")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.read_file("flow/flow.toml")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.file_info("flow/prompt.md")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.search_text("flow", "prompt")

    found = workspace.find_files(".", "*.md")
    assert "flow/prompt.md" not in found

    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.write_file("flow/new.md", "new")
    with pytest.raises(WorkspaceError, match="files is not allowed through workspace file access\\."):
        workspace.delete_file("flow/prompt.md")


def test_read_file_supports_inclusive_line_range(tmp_path) -> None:
    (tmp_path / "large.txt").write_text(
        "one\ntwo\nthree\nfour\n",
        encoding="utf-8",
    )

    result = _workspace(tmp_path).read_file(
        "large.txt",
        start_line=2,
        end_line=3,
    )

    assert result == "two\nthree\n"


def test_read_file_supports_open_line_ranges(tmp_path) -> None:
    (tmp_path / "lines.txt").write_text(
        "one\ntwo\nthree\nfour",
        encoding="utf-8",
    )
    workspace = _workspace(tmp_path)

    assert workspace.read_file("lines.txt", end_line=2) == "one\ntwo\n"
    assert workspace.read_file("lines.txt", start_line=3) == "three\nfour"


def test_read_file_range_can_read_large_text_file(tmp_path) -> None:
    prefix = "x" * 600_000 + "\n"
    middle = "wanted\n"
    suffix = "y" * 600_000 + "\n"
    (tmp_path / "large.txt").write_text(
        prefix + middle + suffix,
        encoding="utf-8",
    )
    workspace = _workspace(tmp_path)

    with pytest.raises(WorkspaceError, match="read limit of"):
        workspace.read_file("large.txt")

    assert workspace.read_file("large.txt", start_line=2, end_line=2) == middle


@pytest.mark.parametrize(
    ("start_line", "end_line", "message"),
    [
        (0, None, "start_line"),
        (-1, None, "start_line"),
        (True, None, "start_line"),
        (None, 0, "end_line"),
        (None, False, "end_line"),
        (4, 3, "exceed"),
    ],
)
def test_read_file_rejects_invalid_line_ranges(
    tmp_path,
    start_line,
    end_line,
    message,
) -> None:
    (tmp_path / "lines.txt").write_text("one\ntwo\n", encoding="utf-8")

    with pytest.raises(WorkspaceError, match=message):
        _workspace(tmp_path).read_file(
            "lines.txt",
            start_line=start_line,
            end_line=end_line,
        )


def test_read_file_range_beyond_eof_is_explicit(tmp_path) -> None:
    (tmp_path / "lines.txt").write_text("one\ntwo\n", encoding="utf-8")

    assert (
        _workspace(tmp_path).read_file("lines.txt", start_line=5, end_line=8)
        == "(No lines in requested range)"
    )


def test_read_file_range_preserves_empty_file_marker(tmp_path) -> None:
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")

    assert (
        _workspace(tmp_path).read_file("empty.txt", start_line=1, end_line=2)
        == "(Empty file)"
    )


def test_read_file_range_normalizes_crlf_like_full_read(tmp_path) -> None:
    (tmp_path / "lines.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")

    assert (
        _workspace(tmp_path).read_file("lines.txt", start_line=2, end_line=3)
        == "two\nthree\n"
    )


def test_read_file_rejects_line_range_for_pdf(tmp_path, monkeypatch) -> None:
    (tmp_path / "document.pdf").write_bytes(b"%PDF-placeholder")

    def should_not_run(_path):
        raise AssertionError("PDF extraction must not run for line ranges")

    monkeypatch.setattr("cli_agent.platform.workspace_io.read_pdf_text", should_not_run)

    with pytest.raises(WorkspaceError, match="start_line/end_line are not supported for PDF files\\."):
        _workspace(tmp_path).read_file(
            "document.pdf",
            start_line=1,
            end_line=10,
        )


def test_read_file_range_rejects_oversized_selected_text(tmp_path) -> None:
    (tmp_path / "large.txt").write_text(
        ("x" * 600_000 + "\n") * 2,
        encoding="utf-8",
    )

    with pytest.raises(WorkspaceError, match="Requested file range exceeds the read limit of 1000000 Bytes: 'large\\.txt"):
        _workspace(tmp_path).read_file("large.txt", start_line=1, end_line=2)


def test_read_file_range_scan_limit_counts_raw_crlf_bytes(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "lines.txt").write_bytes(b"a\r\nb\r\nc\r\n")
    monkeypatch.setattr("cli_agent.platform.workspace_io.MAX_READ_RANGE_SCAN_BYTES", 6)
    monkeypatch.setattr("cli_agent.platform.workspace_io.READ_RANGE_CHUNK_BYTES", 4)

    with pytest.raises(WorkspaceError, match="File range exceeds the scan limit of"):
        _workspace(tmp_path).read_file("lines.txt", start_line=3, end_line=3)


def test_read_file_range_handles_utf8_character_across_binary_chunks(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "utf8.txt").write_text("a\näöü\nz\n", encoding="utf-8")
    monkeypatch.setattr("cli_agent.platform.workspace_io.READ_RANGE_CHUNK_BYTES", 3)

    assert (
        _workspace(tmp_path).read_file("utf8.txt", start_line=2, end_line=2)
        == "äöü\n"
    )


@pytest.mark.parametrize("directory", ["secrets", "credentials"])
def test_sensitive_named_directories_protect_descendants_recursively(
    tmp_path: Path,
    directory: str,
) -> None:
    sensitive_dir = tmp_path / directory
    sensitive_dir.mkdir()
    secret = sensitive_dir / "service.json"
    secret.write_text('{"token":"secret"}', encoding="utf-8")
    (tmp_path / "source.json").write_text('{"safe":true}', encoding="utf-8")
    workspace = _workspace(tmp_path)

    assert directory not in workspace.list_files(".")

    with pytest.raises(WorkspaceError, match="Reading secret, credential or protected agent files is not allowed through "):
        workspace.list_files(directory)
    with pytest.raises(WorkspaceError, match="Reading secret, credential or protected agent files is not allowed through "):
        workspace.read_file(f"{directory}/service.json")
    with pytest.raises(WorkspaceError, match="Reading secret, credential or protected agent files is not allowed through "):
        workspace.file_info(f"{directory}/service.json")
    with pytest.raises(WorkspaceError, match="Reading secret, credential or protected agent files is not allowed through "):
        workspace.copy_file(f"{directory}/service.json", "copy.json")
    with pytest.raises(WorkspaceError, match="Modifying|protected"):
        workspace.write_file(f"{directory}/service.json", '{"changed":true}')
    with pytest.raises(WorkspaceError, match="Modifying|protected"):
        workspace.copy_file("source.json", f"{directory}/copy.json")
    with pytest.raises(WorkspaceError, match="Modifying|protected"):
        workspace.move_file(f"{directory}/service.json", "moved.json")

    assert secret.read_text(encoding="utf-8") == '{"token":"secret"}'
    assert not (tmp_path / "copy.json").exists()
    assert not (sensitive_dir / "copy.json").exists()
    assert not (tmp_path / "moved.json").exists()


@pytest.mark.parametrize("ancestor_name", ["secrets", "credentials", ".git", ".ssh"])
def test_sensitive_workspace_ancestor_name_does_not_poison_workspace(
    tmp_path: Path,
    ancestor_name: str,
) -> None:
    workspace_dir = tmp_path / ancestor_name / "project"
    workspace_dir.mkdir(parents=True)
    (workspace_dir / "readme.txt").write_text("ok", encoding="utf-8")

    workspace = _workspace(workspace_dir)

    assert workspace.read_file("readme.txt") == "ok"
    assert "readme.txt" in workspace.list_files(".")


@pytest.mark.parametrize("workspace_name", ["secrets", "credentials", ".git", ".ssh"])
def test_sensitive_workspace_root_name_protects_all_descendants(
    tmp_path: Path,
    workspace_name: str,
) -> None:
    workspace_dir = tmp_path / workspace_name
    workspace_dir.mkdir()
    (workspace_dir / "service.json").write_text('{"token":"secret"}', encoding="utf-8")

    workspace = _workspace(workspace_dir)

    with pytest.raises(WorkspaceError, match="Reading secret, credential or protected agent files is not allowed through "):
        workspace.read_file("service.json")
    with pytest.raises(WorkspaceError, match="Reading secret, credential or protected agent files is not allowed through "):
        workspace.list_files(".")


def test_latin1_read_search_and_preserve_encoding(tmp_path):
    path = tmp_path / "messages.properties"
    path.write_bytes(b"title=Gr\xfc\xdfe\n")
    workspace = _workspace(tmp_path)
    assert workspace.read_file(path.name) == "title=Grüße\n"
    assert workspace.read_file(path.name, start_line=1, end_line=1) == "title=Grüße\n"
    assert '"line": 1' in workspace.search_text(".", "Grüße")
    workspace.write_file(path.name, "title=Änderung\n")
    assert path.read_bytes() == "title=Änderung\n".encode("iso-8859-1")


def test_latin1_write_rejects_unrepresentable_without_modifying(tmp_path):
    path = tmp_path / "old.properties"
    original = b"name=\xe4\n"
    path.write_bytes(original)
    with pytest.raises(WorkspaceError, match="Kodierung"):
        _workspace(tmp_path).write_file(path.name, "name=🦄\n")
    assert path.read_bytes() == original


def test_latin1_fallback_rejects_binary_data(tmp_path):
    path = tmp_path / "binary.properties"
    path.write_bytes(b"foo=\xff\x00\n")
    with pytest.raises(WorkspaceError, match="File is not supported UTF-8/ISO-8859-1 text: 'binary\\.properties"):
        _workspace(tmp_path).read_file(path.name)
    with pytest.raises(WorkspaceError, match="Kodierung"):
        _workspace(tmp_path).write_file(path.name, "safe")
    assert path.read_bytes() == b"foo=\xff\x00\n"


def test_latin1_ranged_read_uses_one_bounded_scan(tmp_path, monkeypatch):
    path = tmp_path / "long.properties"
    path.write_bytes(b"a" * 9000 + b"\xe4\n")
    monkeypatch.setattr("cli_agent.platform.workspace_io.READ_RANGE_CHUNK_BYTES", 512)
    monkeypatch.setattr("cli_agent.platform.workspace_io.MAX_READ_RANGE_SCAN_BYTES", 10_000)

    from cli_agent.security import filesystem_security

    original_read = filesystem_security.os.read
    identity = path.stat()
    scanned = []

    def tracked_read(fd, length):
        result = original_read(fd, length)
        status = filesystem_security.os.fstat(fd)
        if (status.st_dev, status.st_ino) == (identity.st_dev, identity.st_ino):
            scanned.append(len(result))
        return result

    monkeypatch.setattr(filesystem_security.os, "read", tracked_read)
    assert _workspace(tmp_path).read_file(
        "long.properties", start_line=1, end_line=1
    ) == "a" * 9000 + "ä\n"
    assert sum(scanned) == 9002


def test_latin1_range_scan_limit_is_not_reset_on_late_decode_error(
    tmp_path, monkeypatch,
):
    path = tmp_path / "long.properties"
    path.write_bytes(b"x" * 9000 + b"\xe4\n")
    monkeypatch.setattr("cli_agent.platform.workspace_io.READ_RANGE_CHUNK_BYTES", 512)
    monkeypatch.setattr("cli_agent.platform.workspace_io.MAX_READ_RANGE_SCAN_BYTES", 9_000)
    with pytest.raises(WorkspaceError, match="File range exceeds the scan limit of"):
        _workspace(tmp_path).read_file(
            "long.properties", start_line=1, end_line=1
        )

def test_relative_protections_are_workspace_relative(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    cwd = tmp_path / "caller"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    (root / "secret.txt").write_text("secret")
    (root / "immutable.txt").write_text("immutable")
    workspace = Workspace.from_directory(
        root, McpServerConfig(name="os", config={"allow_write_files": True}),
        protected_paths=(Path("secret.txt"), cwd / "external.toml"),
        mutation_protected_paths=(Path("immutable.txt"),),
    )
    with pytest.raises(WorkspaceError):
        workspace.read_file("secret.txt")
    with pytest.raises(WorkspaceError):
        workspace.write_file("immutable.txt", "modified")
    assert "immutable" in workspace.read_file("immutable.txt")
    assert (root / "immutable.txt").read_text() == "immutable"


@pytest.mark.parametrize("field", ["protected_paths", "mutation_protected_paths"])
@pytest.mark.parametrize("path", [Path("../outside"), Path("C:relative"), Path(r"\outside")])
def test_relative_protection_cannot_silently_escape(tmp_path, field, path):
    with pytest.raises(WorkspaceError, match="protection paths"):
        Workspace.from_directory(tmp_path, McpServerConfig(name="os"), **{field: (path,)})


def test_readonly_workspace_denies_direct_mutations(tmp_path):
    root = tmp_path.resolve()
    (root / "file.txt").write_text("original")
    workspace = Workspace.from_directory(root, McpServerConfig(name="os"))
    assert not workspace.writable
    assert "original" in workspace.read_file("file.txt")
    for operation, args in (
        ("resolve_writable_file", ("file.txt",)),
        ("write_file", ("file.txt", "bad")),
        ("write_file", ("new.txt", "bad")),
        ("delete_file", ("file.txt",)),
        ("copy_file", ("file.txt", "copy.txt")),
        ("move_file", ("file.txt", "move.txt")),
        ("make_directory", ("newdir",)),
    ):
        with pytest.raises(WorkspaceError, match="read-only"):
            getattr(workspace, operation)(*args)
    assert (root / "file.txt").read_text() == "original"
    assert list(root.iterdir()) == [root / "file.txt"]


def test_large_old_file_rejected_before_read_or_staging(tmp_path, monkeypatch):
    file = tmp_path / "large.txt"
    file.write_bytes(b"x" * 51)
    monkeypatch.setattr(workspace_io, "MAX_WORKSPACE_WRITE_BYTES", 50)
    def unexpected(*args, **kwargs):
        pytest.fail("Oversize file must not be read or staged")
    monkeypatch.setattr(workspace_io, "read_bounded_regular_file", unexpected)
    monkeypatch.setattr(workspace_io, "atomic_write", unexpected)
    with pytest.raises(WorkspaceError, match="write inspection limit"):
        _workspace(tmp_path).write_file(file.name, "x")
    assert file.read_bytes() == b"x" * 51
    assert list(tmp_path.iterdir()) == [file]


@pytest.mark.parametrize("content", ["ä" * 26, "\n" * 26, "x" * 51])
def test_new_content_limit_includes_encoding_and_line_endings(tmp_path, monkeypatch, content):
    file = tmp_path / "original.txt"
    file.write_bytes(b"old\r\n")
    monkeypatch.setattr(workspace_io, "MAX_WORKSPACE_WRITE_BYTES", 50)
    with pytest.raises(WorkspaceError, match="New file exceeds"):
        _workspace(tmp_path).write_file(file.name, content)
    assert file.read_bytes() == b"old\r\n"
    assert list(tmp_path.iterdir()) == [file]


def test_atomic_write_reads_original_once(tmp_path, monkeypatch):
    file = tmp_path / "original.txt"
    file.write_bytes(b"old\r\n")
    reader = workspace_io.read_bounded_regular_file
    calls = []
    def tracked(*args, **kwargs):
        calls.append(kwargs["max_bytes"])
        return reader(*args, **kwargs)
    monkeypatch.setattr(workspace_io, "read_bounded_regular_file", tracked)
    _workspace(tmp_path).write_file(file.name, "new\n")
    assert calls == [workspace_io.MAX_WORKSPACE_WRITE_BYTES]
    assert file.read_bytes() == b"new\r\n"
    assert list(tmp_path.iterdir()) == [file]


@pytest.mark.parametrize("exists", [True, False])
def test_atomic_write_flush_failure_preserves_original_and_removes_staging(tmp_path, monkeypatch, exists):
    file = tmp_path / "original.txt"
    if exists:
        file.write_text("old")
    def fail(_fd):
        raise OSError("simulated disk failure")
    monkeypatch.setattr(workspace_atomic_write.os, "fsync", fail)
    with pytest.raises(WorkspaceError, match="geschrieben"):
        _workspace(tmp_path).write_file(file.name, "new")
    if exists:
        assert file.read_text() == "old"
        assert list(tmp_path.iterdir()) == [file]
    else:
        assert not list(tmp_path.iterdir())


def test_atomic_overwrite_commit_failure_preserves_original(tmp_path, monkeypatch):
    import os
    file = tmp_path / "original.txt"
    file.write_text("old")
    def fail(*args):
        raise OSError("simulated replacement failure")
    if os.name == "nt":
        monkeypatch.setattr(workspace_atomic_write, "_windows_replace", fail)
    else:
        monkeypatch.setattr(workspace_atomic_write.os, "replace", fail)
    with pytest.raises(WorkspaceError, match="geschrieben"):
        _workspace(tmp_path).write_file(file.name, "new")
    assert file.read_text() == "old"
    assert list(tmp_path.iterdir()) == [file]


@pytest.mark.parametrize("existing", [True, False])
def test_target_changed_before_commit_is_never_overwritten(tmp_path, monkeypatch, existing):
    file = tmp_path / "original.txt"
    if existing:
        file.write_text("old")
    real_write = workspace_io.atomic_write
    def race(target, data, *, previous, revalidate):
        def changed():
            target.write_text("foreign update")
            revalidate()
        return real_write(target, data, previous=previous, revalidate=changed)
    monkeypatch.setattr(workspace_io, "atomic_write", race)
    with pytest.raises(WorkspaceError, match="changed before"):
        _workspace(tmp_path).write_file(file.name, "new")
    assert file.read_text() == "foreign update"
    assert list(tmp_path.iterdir()) == [file]


def test_staging_names_are_reserved(tmp_path):
    private = tmp_path / ".cli-agent-write-leftover.tmp"
    private.write_bytes(b"private")
    workspace = _workspace(tmp_path)
    assert private.name not in workspace.list_files(".")
    for action, args in [
        (workspace.read_file, (private.name,)),
        (workspace.write_file, (private.name, "bad")),
        (workspace.delete_file, (private.name,)),
    ]:
        with pytest.raises(WorkspaceError):
            action(*args)
    assert private.read_bytes() == b"private"


def test_atomic_write_preserves_posix_permissions_and_xattrs(tmp_path):
    import os
    import stat
    if os.name != "posix" or not hasattr(os, "setxattr"):
        pytest.skip("Linux permission and xattr semantics")
    file = tmp_path / "original.txt"
    file.write_text("old")
    file.chmod(0o640)
    try:
        os.setxattr(file, "user.cli-agent-test", b"preserve")
    except OSError:
        pytest.skip("xattrs unavailable on test volume")
    old = file.stat()
    _workspace(tmp_path).write_file(file.name, "replacement")
    new = file.stat()
    assert file.read_text() == "replacement"
    assert new.st_ino != old.st_ino
    assert stat.S_IMODE(new.st_mode) == 0o640
    assert (new.st_uid, new.st_gid) == (old.st_uid, old.st_gid)
    assert os.getxattr(file, "user.cli-agent-test") == b"preserve"


def test_atomic_write_does_not_bypass_file_permissions(tmp_path):
    import os
    if os.name == "posix" and os.geteuid() == 0:
        pytest.skip("root can write read-only files")
    file = tmp_path / "original.txt"
    file.write_text("old")
    file.chmod(0o444)
    try:
        with pytest.raises(WorkspaceError, match="geschrieben"):
            _workspace(tmp_path).write_file(file.name, "new")
        assert file.read_text() == "old"
    finally:
        file.chmod(0o600)


def test_atomic_write_preserves_windows_explicit_dacl(tmp_path):
    import os
    import subprocess
    if os.name != "nt":
        pytest.skip("Windows ACL semantics")
    file = tmp_path / "original.txt"
    file.write_text("old")
    # Convert inherited ACEs into explicit ACEs, so replacing with just the
    # parent-directory default ACL would violate this file's policy.
    subprocess.run(["icacls", str(file), "/inheritance:d"], check=True, capture_output=True)
    before = subprocess.check_output(["icacls", str(file)])
    _workspace(tmp_path).write_file(file.name, "new")
    after = subprocess.check_output(["icacls", str(file)])
    assert before == after
    assert file.read_text() == "new"
    assert list(tmp_path.iterdir()) == [file]


def test_atomic_new_file_cannot_overwrite_created_target_at_commit(tmp_path, monkeypatch):
    import os
    target = tmp_path / "new.txt"
    name = "rename" if os.name == "nt" else "link"
    method = getattr(workspace_atomic_write.os, name)
    def create_before_commit(src, dst, *args, **kwargs):
        target.write_text("external")
        return method(src, dst, *args, **kwargs)
    monkeypatch.setattr(workspace_atomic_write.os, name, create_before_commit)
    with pytest.raises(WorkspaceError, match="geschrieben"):
        _workspace(tmp_path).write_file(target.name, "new")
    assert target.read_text() == "external"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("kind", ["full", "range", "search"])
def test_workspace_text_reads_reject_replaced_symlink(tmp_path, monkeypatch, kind):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "target.txt"
    outside = tmp_path / "outside.txt"
    target.write_text("ordinary text\n", encoding="utf-8")
    outside.write_text("outside-only-secret\n", encoding="utf-8")
    # Verify that this filesystem supports file symlinks before the swap.
    probe = workspace / "probe"
    try:
        probe.symlink_to(outside)
    except OSError:
        pytest.skip("File symlinks are unavailable")
    probe.unlink()
    name = "read_bounded_regular_file" if kind == "full" else "bounded_regular_file_chunks"
    real_reader = getattr(workspace_io, name)

    def swapped(root, relative, **kwargs):
        assert relative == target.name
        target.unlink()
        target.symlink_to(outside)
        return real_reader(root, relative, **kwargs)

    monkeypatch.setattr(workspace_io, name, swapped)
    ws = _workspace(workspace)
    with pytest.raises(WorkspaceError):
        if kind == "full":
            ws.read_file(target.name)
        elif kind == "range":
            ws.read_file(target.name, start_line=1, end_line=1)
        else:
            ws.search_text(target.name, "outside-only-secret")
