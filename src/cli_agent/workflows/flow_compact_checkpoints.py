"""Durable, bounded completion records for compact child flow invocations.

Intermediate output deletion is deliberately restricted to paths reported by
the executing child; this module never expands wildcard output templates.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Callable, NamedTuple

from cli_agent.context.file_context import read_existing_output_text
from cli_agent.workflows.flow_json_operations import _JsonNumber
from cli_agent.security.filesystem_security import path_entry_is_symlink_or_reparse

MARKER_DIRECTORY = ".cli-agent/flow-checkpoints"
MAX_MARKERS = 100_000
MAX_MARKER_BYTES = 100_000_000
MAX_DEFINITION_FILES = 256
MAX_DEFINITION_BYTES = 1_000_000


class CompletionRecord(NamedTuple):
    result: str
    is_json: bool
    # Paths are returned only after the entire marker was verified.
    preserved_json: tuple[tuple[Path, bytes], ...]
    preserved_outputs: tuple[tuple[Path, bool, bool], ...]


def _read_marker(path: Path) -> str:
    # Markers live under the deliberately LLM-inaccessible .cli-agent tree.
    # The ordinary output reader intentionally rejects that directory.
    if path_entry_is_symlink_or_reparse(path):
        raise ValueError("Unsafe compact checkpoint marker.")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MARKER_BYTES:
            raise ValueError("Invalid compact checkpoint marker type or size.")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_MARKER_BYTES + 1)
        if len(data) > MAX_MARKER_BYTES:
            raise ValueError("Compact checkpoint marker exceeds size limit.")
        return data.decode("utf-8").removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    finally:
        os.close(fd)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _typed_identity_value(value: Any) -> Any:
    """Canonical and injective encoding of the supported flow-input JSON types.

    _JsonNumber is a *str subclass*. Plain json.dumps would conflate the
    numeric literal 1.5 with the string "1.5", yielding unsafe cache hits.
    Every node receives a type discriminator; object keys are sorted.
    """
    if isinstance(value, _JsonNumber):
        return ["number", str(value)]
    if value is None:
        return ["null"]
    if type(value) is bool:
        return ["bool", value]
    if type(value) is int:
        return ["integer", str(value)]
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("Nonfinite flow input cannot be checkpointed.")
        return ["float", repr(value)]
    if type(value) is str:
        return ["string", value]
    if isinstance(value, list):
        return ["array", [_typed_identity_value(item) for item in value]]
    if isinstance(value, dict):
        if not all(type(key) is str for key in value):
            raise TypeError("Flow input keys must be strings.")
        return [
            "object",
            [[key, _typed_identity_value(value[key])] for key in sorted(value)],
        ]
    raise TypeError(f"Unsupported flow input identity type: {type(value).__name__}")


def _checked_flow_definition_path(workspace: Path, candidate: Path) -> Path:
    """Resolve only static workspace-local flow declarations, never links."""
    candidate = candidate if candidate.is_absolute() else workspace / candidate
    # Check each lexical component before opening. Unlike Path.resolve,
    # this rejects rather than follows symlink and reparse-point ancestors.
    relative = candidate.relative_to(workspace)
    current = workspace
    for part in relative.parts:
        if part in {"", ".", ".."}:
            raise ValueError("Unsafe compact flow definition path.")
        current = current / part
        if path_entry_is_symlink_or_reparse(current):
            raise ValueError(f"Unsafe compact flow definition path: {current}")
    if not candidate.is_file():
        raise ValueError(f"Compact flow definition is not a file: {candidate}")
    return candidate


def _definition_fingerprints(
    workspace: Path, flow_source: Path,
) -> tuple[str, dict[str, str]]:
    """Read the bounded static descendant DAG so parent markers cannot hide
    edits to child TOML definitions.

    The Flow Runner already restricts subflow references to static paths and
    validates cycles and interfaces before execution. This separate identity
    calculation deliberately applies its own path and resource limits.
    """
    seen: dict[str, str] = {}
    root_key = flow_source.relative_to(workspace).as_posix()

    def visit(source: Path) -> None:
        path = _checked_flow_definition_path(workspace, source)
        relative = path.relative_to(workspace).as_posix()
        if relative in seen:
            return
        if len(seen) >= MAX_DEFINITION_FILES:
            raise ValueError("Too many transitive compact flow definitions.")
        data = path.read_bytes()
        if len(data) > MAX_DEFINITION_BYTES:
            raise ValueError("Compact flow definition exceeds size limit.")
        seen[relative] = hashlib.sha256(data).hexdigest()
        try:
            values = tomllib.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f"Invalid compact flow definition: {path}") from exc
        for step in values.get("steps", []):
            if not isinstance(step, dict):
                continue
            schema_name = step.get("output_schema")
            if schema_name is not None:
                if not isinstance(schema_name, str) or not schema_name or "${" in schema_name:
                    raise ValueError("Invalid static JSON Schema reference.")
                schema_path = _checked_flow_definition_path(workspace, Path(schema_name))
                schema_key = schema_path.relative_to(workspace).as_posix()
                if schema_key not in seen:
                    if len(seen) >= MAX_DEFINITION_FILES:
                        raise ValueError("Too many transitive compact flow inputs.")
                    schema_data = schema_path.read_bytes()
                    if len(schema_data) > 65536:
                        raise ValueError("Compact JSON Schema exceeds 64 KiB.")
                    seen[schema_key] = hashlib.sha256(schema_data).hexdigest()
            if step.get("flow") is not None:
                child = step["flow"]
                if not isinstance(child, str) or not child:
                    raise ValueError("Invalid static subflow reference.")
                visit(Path(child))

    visit(flow_source)
    root_digest = seen.pop(root_key)
    return root_digest, seen


def checkpoint_path(
    workspace: Path, flow_source: Path, namespace: str, flow_input: dict[str, Any],
    *, flow_root: Path | None = None, root_identity: str | None = None,
) -> tuple[Path, str]:
    """Hash an invocation, its flow definitions, and referenced JSON Schemas."""
    root = flow_root or workspace
    definition_hash, descendants = _definition_fingerprints(root, flow_source)
    identity_fields = {
        "flow": flow_source.relative_to(root).as_posix(),
        "definition_sha256": definition_hash,
        "namespace": namespace,
        "input": _typed_identity_value(flow_input),
    }
    if root != workspace:
        identity_fields["flow_root"] = str(root)
    if root_identity is not None:
        identity_fields["root_invocation"] = root_identity
    # Keep existing leaf identities valid; only parents that declare child
    # flows require the new descendant-dependent identity.
    if descendants:
        identity_fields["descendant_definitions"] = descendants
    identity = json.dumps(
        identity_fields,
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    key = _digest(identity)
    return workspace / MARKER_DIRECTORY / (key + ".json"), key


def snapshot_markers(workspace: Path) -> dict[str, bytes]:
    """Capture existing marker fingerprints before execution begins.

    Newly generated marker files are never accepted during the same run.
    """
    folder = workspace / MARKER_DIRECTORY
    if not folder.exists():
        return {}
    if path_entry_is_symlink_or_reparse(folder) or not folder.is_dir():
        raise ValueError("Unsafe compact checkpoint directory.")
    # Check every ancestor, including .cli-agent, for indirection.
    current = workspace
    for name in Path(MARKER_DIRECTORY).parts:
        current = current / name
        if path_entry_is_symlink_or_reparse(current):
            raise ValueError("Unsafe compact checkpoint directory.")
    result: dict[str, bytes] = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            if len(result) >= MAX_MARKERS:
                raise ValueError("Too many compact checkpoint markers.")
            path = Path(entry.path)
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                raise ValueError("Unsafe compact checkpoint entry.")
            if path.stat().st_size > MAX_MARKER_BYTES:
                raise ValueError("Compact checkpoint marker exceeds size limit.")
            text = _read_marker(path)
            result[entry.name] = hashlib.sha256(text.encode("utf-8")).digest()
    return result


def read_checkpoint(
    workspace: Path,
    flow_source: Path,
    namespace: str,
    flow_input: dict[str, Any],
    run_start_markers: dict[str, bytes],
    resolve_path: Callable[[Path], Path],
    *, flow_root: Path | None = None, root_identity: str | None = None,
) -> CompletionRecord | None:
    path, key = checkpoint_path(workspace, flow_source, namespace, flow_input, flow_root=flow_root, root_identity=root_identity)
    fingerprint = run_start_markers.get(path.name)
    if fingerprint is None:
        return None
    # Re-check the protected parent directories at the point of use; a
    # run-start validation alone must not authorize later path replacement.
    current = workspace
    for component in Path(MARKER_DIRECTORY).parts:
        current = current / component
        if path_entry_is_symlink_or_reparse(current):
            raise ValueError("Compact checkpoint directory was replaced by a link.")
    if path.is_symlink() or path_entry_is_symlink_or_reparse(path):
        raise ValueError("Compact checkpoint marker was replaced by a link.")
    text = _read_marker(path)
    if hashlib.sha256(text.encode("utf-8")).digest() != fingerprint:
        raise ValueError(f"Compact checkpoint changed since run startup: {path}")
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid compact checkpoint: {path}") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("version") != 1
        or payload.get("identity") != key
        or not isinstance(payload.get("result"), str)
        or type(payload.get("is_json")) is not bool
        or not isinstance(payload.get("preserved"), list)
    ):
        raise ValueError(f"Invalid compact checkpoint: {path}")
    preserved_json: list[tuple[Path, bytes]] = []
    preserved_outputs: list[tuple[Path, bool, bool]] = []
    for file in payload["preserved"]:
        if (
            not isinstance(file, dict)
            or not isinstance(file.get("path"), str)
            or not isinstance(file.get("sha256"), str)
            or type(file.get("is_json")) is not bool
            or type(file.get("allow_replace", False)) is not bool
        ):
            raise ValueError("Invalid preserved output in compact checkpoint.")
        target = resolve_path(Path(file["path"]))
        if not target.is_file():
            raise ValueError(f"Preserved compact checkpoint output is missing: {target}")
        current = read_existing_output_text(
            workspace, target, max_bytes=MAX_MARKER_BYTES,
        )
        if _digest(current) != file["sha256"]:
            raise ValueError(f"Preserved compact checkpoint output changed: {target}")
        preserved_outputs.append((
            target, file["is_json"], file.get("allow_replace", False),
        ))
        if file["is_json"]:
            preserved_json.append((target, hashlib.sha256(current.encode("utf-8")).digest()))
    return CompletionRecord(
        payload["result"], payload["is_json"],
        tuple(preserved_json), tuple(preserved_outputs),
    )


def write_checkpoint(
    workspace: Path,
    flow_source: Path,
    namespace: str,
    flow_input: dict[str, Any],
    result: str,
    is_json: bool,
    preserved: list[dict[str, Any]],
    ensure_parent: Callable[[Path], None],
    *, flow_root: Path | None = None, root_identity: str | None = None,
) -> None:
    """Atomically publish completion before callers remove intermediates."""
    path, key = checkpoint_path(workspace, flow_source, namespace, flow_input, flow_root=flow_root, root_identity=root_identity)
    payload = json.dumps(
        {
            "version": 1, "identity": key, "result": result,
            "is_json": is_json, "preserved": preserved,
        },
        ensure_ascii=False, separators=(",", ":"),
    )
    if len(payload.encode("utf-8")) > MAX_MARKER_BYTES:
        raise ValueError("Compact checkpoint result exceeds size limit.")
    ensure_parent(path)
    if path_entry_is_symlink_or_reparse(path):
        raise ValueError("Unsafe compact checkpoint target.")
    fd, temporary = tempfile.mkstemp(prefix=".compact-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if path_entry_is_symlink_or_reparse(path):
            raise ValueError("Unsafe compact checkpoint target.")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def cleanup_files(
    workspace: Path,
    entries: list[tuple[Path, str]],
    resolve_path: Callable[[Path], Path],
) -> int:
    """Delete only owned, unchanged files after the completion record exists."""
    removed = 0
    for path, expected_hash in entries:
        target = resolve_path(path.relative_to(workspace))
        if not target.is_file():
            continue
        content = read_existing_output_text(
            workspace, target, max_bytes=MAX_MARKER_BYTES,
        )
        if _digest(content) != expected_hash:
            raise ValueError(f"Intermediate checkpoint changed before cleanup: {target}")
        target.unlink()
        removed += 1
    return removed
