"""Regression tests for bounded verified descriptor reads."""
from pathlib import Path

import pytest

from cli_agent.security.filesystem_security import read_bounded_regular_file


@pytest.mark.parametrize("relative", ["", "../outside", "/absolute", "C:/outside"])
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
