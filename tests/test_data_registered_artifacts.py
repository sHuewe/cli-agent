"""The Data worker receives only the private registration snapshot, not a workspace grant."""
import json

import pytest

from cli_agent.data.data_operations import DataOperations, DataOperationError
from cli_agent.data.dataframe_operations import DataFrameOperations
from cli_agent.data.data_mcp_server import create_server
from cli_agent.platform.os_operations import AllowedPath, Workspace
from cli_agent.security.mcp_result_artifacts import (
    McpResultArtifacts, RegisteredArtifactReader,
)
from cli_agent.settings.config import McpServerConfig


def test_registered_data_only_reads_exact_current_session_bytes(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    own = McpResultArtifacts(workspace, ())
    other = McpResultArtifacts(workspace, ())
    registry = tmp_path / "registry.json"
    good = own.save('{"points":[{"t":"2026-01-01T00:00:00Z","v":1},{"t":"2026-01-01T00:00:02Z","v":3}]}', structured=True)
    foreign = other.save('{"rows":[{"v":99}]}', structured=True)
    (workspace / "normal.json").write_text('[{"v":42}]', encoding="utf-8")
    (workspace / ".cli-agent" / "project.toml").write_text("private", encoding="utf-8")
    fabricated = own.session_directory / "fabricated.json"
    fabricated.write_text('[{"v":77}]', encoding="utf-8")
    own.write_worker_registry(registry)
    protected = Workspace.from_directory(
        workspace, McpServerConfig(name="data", config={"allow_write_files": False}),
        allowed_paths=(AllowedPath(own.session_directory, "read"),),
    )
    reader = RegisteredArtifactReader(protected, registry)
    operations = DataOperations(None, artifact_reader=reader)
    assert operations._read_records(good, records_path="/points")[1][0]["v"] == 1
    assert operations._read_records(good) == operations._read_records(good, records_path="/points")
    assert "/points" in operations.inspect_json(good)
    frames = DataFrameOperations(operations)
    result = frames.analyze_intervals(
        good, time_column="t", value_column="v", condition="gte",
        threshold=1, max_gap_seconds=3,
    )
    assert result.structuredContent["rows"][0]["integral_value_seconds"] == 2
    exposed = json.loads(own.metadata_result(result, json.dumps(result.structuredContent)))
    own.write_worker_registry(registry)
    assert operations._read_records(exposed["workspace_path"], records_path=exposed["records_path"])[1][0]["sample_count"] == 1
    for invalid in (
        foreign, fabricated.relative_to(workspace).as_posix(), "normal.json",
        ".cli-agent/project.toml", str(workspace / good), "../registry.json",
        good.replace(".cli-agent/", ".cli-agent/../.cli-agent/"),
    ):
        with pytest.raises(DataOperationError):
            operations._read_records(invalid)
        with pytest.raises(DataOperationError):
            operations.inspect_json(invalid)
    # A worker with OS-read can still read normal data but cannot bypass
    # registration by falling back to its ordinary workspace.
    regular = Workspace.from_directory(workspace, McpServerConfig(name="data"))
    read_ops = DataOperations(regular, artifact_reader=reader)
    assert read_ops._read_records("normal.json")[1] == [{"v": 42}]
    with pytest.raises(RuntimeError):
        read_ops._read_records(fabricated.relative_to(workspace).as_posix())
    # In-place modification of the original inode invalidates its digest.
    path = workspace / good
    path.write_text(path.read_text().replace('"v":1', '"v":9'), encoding="utf-8")
    with pytest.raises(DataOperationError):
        operations._read_records(good, records_path="/points")
    with pytest.raises(DataOperationError):
        operations.inspect_json(good)
    own.cleanup()
    own.write_worker_registry(registry)
    with pytest.raises(DataOperationError):
        operations._read_records(exposed["workspace_path"], records_path="/rows")
    other.cleanup()


def test_artifact_only_worker_has_all_tabular_tools(tmp_path):
    store = McpResultArtifacts(tmp_path, ())
    registry = tmp_path / "registry.json"
    store.write_worker_registry(registry)
    operations = DataOperations(None, artifact_reader=RegisteredArtifactReader(Workspace.from_directory(
        tmp_path, McpServerConfig(name="data"), allowed_paths=(AllowedPath(store.session_directory, "read"),),
    ), registry))
    server = create_server(operations, access="artifacts")
    assert {"wrap_data", "analyze_intervals", "export_data", "inspect_json", "calculate"} <= {
        tool.name for tool in server._tool_manager.list_tools()
    }


def test_registered_reader_enforces_exclusions_and_rejects_replaced_files(tmp_path):
    import os
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = McpResultArtifacts(workspace, ())
    relative = store.save('[{"v":1}]', structured=True)
    artifact = workspace / relative
    registry = tmp_path / "registry.json"
    store.write_worker_registry(registry)
    for excluded in (artifact, artifact.parent):
        ws = Workspace.from_directory(
            workspace, McpServerConfig(name="data"),
            protected_paths=(excluded,),
            allowed_paths=(AllowedPath(store.session_directory, "read"),),
        )
        operations = DataOperations(None, artifact_reader=RegisteredArtifactReader(ws, registry))
        with pytest.raises(DataOperationError):
            operations._read_records(relative)
    ws = Workspace.from_directory(
        workspace, McpServerConfig(name="data"),
        allowed_paths=(AllowedPath(store.session_directory, "read"),),
    )
    operations = DataOperations(None, artifact_reader=RegisteredArtifactReader(ws, registry))
    hardlink = workspace / "other.json"
    try:
        os.link(artifact, hardlink)
    except OSError:
        pass  # Hard links may be unavailable on this filesystem.
    else:
        try:
            with pytest.raises(DataOperationError):
                operations._read_records(relative)
        finally:
            hardlink.unlink()
    # Same bytes at a different inode are still not the registered artifact.
    replacement = workspace / "replacement.json"
    replacement.write_bytes(artifact.read_bytes())
    os.replace(replacement, artifact)
    with pytest.raises(DataOperationError):
        operations._read_records(relative)
    store.cleanup()
