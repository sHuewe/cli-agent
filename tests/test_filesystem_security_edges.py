"""Regression tests for bounded verified descriptor reads."""
import os
from pathlib import Path

import pytest

from cli_agent.security.filesystem_security import read_bounded_regular_file


@pytest.mark.parametrize("relative", [
    "", ".", "../outside", "/absolute", r"\absolute", "C:/outside",
    r"C:\outside", "C:outside", r"\\server\share\outside",
    r"\\?\C:\outside", r"\\.\C:\outside",
])
def test_invalid_read_path_is_rejected(tmp_path: Path, relative: str):
    with pytest.raises(ValueError, match="Invalid secure file path"):
        read_bounded_regular_file(tmp_path, relative, max_bytes=128)


def test_read_rejects_identity_change_and_oversize(tmp_path: Path):
    path = tmp_path / "doc.md"
    path.write_bytes(b"abcdef")
    stat = path.stat()
    with pytest.raises(ValueError, match="replaced"):
        read_bounded_regular_file(
            tmp_path, "doc.md", max_bytes=128,
            expected_identity=(stat.st_dev, stat.st_ino + 1),
        )
    with pytest.raises(ValueError, match="read limit"):
        read_bounded_regular_file(tmp_path, "doc.md", max_bytes=2)
    assert read_bounded_regular_file(
        tmp_path, "doc.md", max_bytes=6,
        expected_identity=(stat.st_dev, stat.st_ino),
    ) == b"abcdef"


@pytest.mark.skipif(os.name != "nt", reason="Windows drive-root-relative path semantics")
@pytest.mark.parametrize("separator", ["/", "\\"])
def test_windows_root_relative_path_cannot_read_existing_outside_file(
    tmp_path: Path, separator: str,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"synthetic outside data")
    # Omit the drive letter, but retain the root separator. On Windows,
    # joining this path would otherwise reset the current directory to the
    # volume root, rather than remain within workspace.
    relative = separator + separator.join(outside.parts[1:])
    assert outside.is_file()
    assert workspace not in outside.parents
    assert (workspace / relative) == outside
    with pytest.raises(ValueError, match="Invalid secure file path"):
        read_bounded_regular_file(workspace, relative, max_bytes=128)
    inside = workspace / "inside.txt"
    inside.write_bytes(b"allowed")
    assert read_bounded_regular_file(workspace, inside.name, max_bytes=128) == b"allowed"


def test_bounded_prefix_scans_large_files_and_closes_early(tmp_path):
    from cli_agent.security.filesystem_security import bounded_regular_file_chunks

    path = tmp_path / "large.txt"
    path.write_bytes(b"a" * 100)
    with bounded_regular_file_chunks(tmp_path, path.name, max_bytes=8,
                                     prefix_only=True, chunk_size=3) as chunks:
        assert list(chunks) == [b"aaa", b"aaa", b"aa"]
    with bounded_regular_file_chunks(tmp_path, path.name, max_bytes=8,
                                     prefix_only=True, chunk_size=3) as chunks:
        assert next(chunks) == b"aaa"
    assert list(chunks) == []
    path.unlink()


@pytest.mark.skipif(os.name != "posix", reason="Windows pinned handles deny concurrent writers")
def test_full_read_rejects_growth_after_descriptor_validation(tmp_path, monkeypatch):
    from cli_agent.security import filesystem_security

    path = tmp_path / "file.txt"
    path.write_bytes(b"abc")
    real_read = filesystem_security.os.read
    identity = path.stat()
    observed = []

    def grow_before_read(fd, size):
        status = os.fstat(fd)
        if (status.st_dev, status.st_ino) == (identity.st_dev, identity.st_ino):
            if not observed:
                with path.open("ab") as writer:
                    writer.write(b"more" * 10)
            block = real_read(fd, size)
            observed.append(len(block))
            return block
        return real_read(fd, size)

    monkeypatch.setattr(filesystem_security.os, "read", grow_before_read)
    with pytest.raises(filesystem_security.FileReadLimitExceeded):
        read_bounded_regular_file(tmp_path, path.name, max_bytes=3)
    # Only the allowed bytes and the one-byte overflow probe are read.
    assert sum(observed) == 4
