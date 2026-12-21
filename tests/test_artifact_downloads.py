"""Export and publication regression tests."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent.platform.artifact_publication import register_artifact
from cli_agent.settings.config import McpServerConfig
from cli_agent.data.data_mcp_server import create_server
from cli_agent.security.mcp_result_artifacts import (
    ArtifactError, McpResultArtifacts, ONLY_METADATA_TO_LLM_KEY, METADATA_FOR_LLM_KEY,
)


class FakeFastMCP:
    def __init__(self, name, *, instructions=None):
        self.tools = {}
        self.instructions = instructions

    def tool(self, **kwargs):
        def decorate(fn):
            self.tools[fn.__name__] = fn
            return fn
        return decorate


@pytest.mark.parametrize("export_format,expected", [
    ("csv", "time,value\n10:00,11\n10:10,12\n"),
    ("json", '"scalar_encoding": "cli-agent-decimal-v1"'),
    ("markdown", "| time | value |"),
])
def test_export_returns_only_metadata_to_model_and_preserves_full_file(
    tmp_path: Path, monkeypatch, export_format, expected,
):
    import cli_agent.data.data_mcp_server as data_server

    monkeypatch.setattr(data_server, "FastMCP", FakeFastMCP)
    rows = [{"time": "10:00", "value": 11}, {"time": "10:10", "value": 12}]
    operations = SimpleNamespace(
        _read_records=lambda **kwargs: (["time", "value"], rows),
        workspace=object(),
    )
    server = create_server(operations, access="read")
    tool = server.tools["export_data"]
    result = tool("input.json", export_format, records_path="/rows")
    assert result.meta[ONLY_METADATA_TO_LLM_KEY] is True
    assert "rows" not in result.meta[METADATA_FOR_LLM_KEY]
    assert "export_content" not in result.meta[METADATA_FOR_LLM_KEY]
    store = McpResultArtifacts(tmp_path, ())
    try:
        model_result = json.loads(
            store.metadata_result(result, json.dumps(result.structuredContent))
        )
        assert "export_content" not in model_result
        assert "10:00" not in json.dumps(model_result)
        assert model_result["row_count"] == 2
        assert model_result["export_format"] == export_format
        name = model_result["workspace_path"]
        assert name.endswith(".md" if export_format == "markdown" else "." + export_format)
        full = store.read_registered(name).decode("utf-8")
        assert expected in full
    finally:
        store.cleanup()


def test_publication_rejects_unregistered_workspace_files(tmp_path: Path):
    store = McpResultArtifacts(tmp_path, ())
    foreign = tmp_path / "secret.txt"
    foreign.write_text("secret", encoding="utf-8")
    with pytest.raises((ValueError, RuntimeError)):
        register_artifact(store, "secret.txt", "secret.txt")

    original = store.save("hello", structured=False)
    identifier, info = register_artifact(store, original, "report.txt")
    assert len(identifier) == 32
    assert info.path == original
    assert store.read_registered(info.path) == b"hello"

    with pytest.raises(ValueError):
        register_artifact(store, original, "../secret.txt")
    with pytest.raises((ValueError, RuntimeError)):
        register_artifact(store, "../secret.txt", "secret.txt")

    store.cleanup()
    with pytest.raises((ValueError, RuntimeError, OSError)):
        store.read_registered(original)


@pytest.mark.parametrize("kind", ["result", "export"])
@pytest.mark.parametrize("modified", [b"HELLO", b"longer than original", b"", b"hi"])
def test_modified_registered_bytes_cannot_be_published_or_deleted(tmp_path, kind, modified):
    import os
    store = McpResultArtifacts(tmp_path, ())
    relative = store.save("hello", structured=False) if kind == "result" else store.save_export("hello", "csv")
    path = tmp_path / relative
    _, published = register_artifact(store, relative, "report.txt")
    old = path.stat()
    path.write_bytes(modified)
    # Even same-size in-place edits with restored mtime must fail.
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    unchanged = path.stat()
    assert (unchanged.st_dev, unchanged.st_ino) == (old.st_dev, old.st_ino)
    with pytest.raises(ArtifactError, match="modified"):
        store.read_registered(published.path)
    with pytest.raises(ArtifactError, match="modified"):
        register_artifact(store, relative, "republication.txt")
    store.cleanup()
    assert path.read_bytes() == modified


def test_artifact_hardlink_rejected_and_preserved(tmp_path):
    import os
    store = McpResultArtifacts(tmp_path, ())
    relative = store.save("hello", structured=False)
    path = tmp_path / relative
    alias = tmp_path / "alias.txt"
    os.link(path, alias)
    with pytest.raises(ArtifactError, match="modified"):
        store.read_registered(relative)
    store.cleanup()
    assert path.read_bytes() == alias.read_bytes() == b"hello"


def test_empty_artifact_is_valid(tmp_path):
    store = McpResultArtifacts(tmp_path, ())
    relative = store.save("", structured=False)
    assert store.read_registered(relative) == b""
    store.cleanup()
    assert not (tmp_path / relative).exists()


def test_failed_artifact_write_is_not_registered_and_counts_quota(tmp_path, monkeypatch):
    from cli_agent.security import mcp_result_artifacts
    store = McpResultArtifacts(tmp_path, ())
    original_open = Path.open

    class FailedWrite:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

        def fileno(self):
            return self.handle.fileno()

        def write(self, payload):
            self.handle.write(payload[:1])
            raise OSError("simulated write failure")

    def fail_open(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        return FailedWrite(handle) if args and args[0] == "xb" else handle

    monkeypatch.setattr(mcp_result_artifacts, "MAX_SESSION_ARTIFACT_BYTES", 5)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_open)
        with pytest.raises(ArtifactError):
            store.save("hello", structured=False)
    partial, = store.session_directory.iterdir()
    with pytest.raises(ArtifactError, match="registriertes"):
        store.read_registered(partial.relative_to(tmp_path).as_posix())
    with pytest.raises(ArtifactError, match="quota"):
        store.save("x", structured=False)
    store.cleanup()
    assert partial.read_bytes() == b"h"
