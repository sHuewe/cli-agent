"""Root inputs and ordinary checkpoint provenance for reusable flows."""
from __future__ import annotations

import contextvars
import copy
import hashlib
import json
import os
import stat
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from cli_agent.context.file_context import read_existing_output_text
from cli_agent.security.filesystem_security import path_entry_is_symlink_or_reparse
from cli_agent.workflows.flow_compact_checkpoints import _typed_identity_value

MAX_INPUT_BYTES = 1_000_000
MAX_INPUT_DEPTH = 32
MAX_INPUT_NODES = 100_000
MAX_OUTPUT_BYTES = 100_000_000
DIRECTORY = ".cli-agent/flow-input-checkpoints"
current_identity: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "flow_root_invocation_identity", default=None,
)


def validate_inputs(names: tuple[str, ...], values: dict[str, Any] | None) -> dict[str, Any]:
    values = {} if values is None else values
    if not isinstance(values, dict) or not all(type(key) is str for key in values):
        raise ValueError("Root flow inputs must be an object with string keys.")
    missing, unknown = set(names) - set(values), set(values) - set(names)
    if missing or unknown:
        raise ValueError(
            "Flow cannot run directly without matching declared inputs; "
            f"missing: {', '.join(sorted(missing))}; unknown: {', '.join(sorted(unknown))}"
        )
    nodes = 0

    def check(value: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if depth > MAX_INPUT_DEPTH or nodes > MAX_INPUT_NODES:
            raise ValueError("Root flow inputs exceed structure limits.")
        if isinstance(value, dict):
            if not all(type(key) is str for key in value):
                raise ValueError("Root flow input keys must be strings.")
            for item in value.values():
                check(item, depth + 1)
        elif isinstance(value, list):
            for item in value:
                check(item, depth + 1)
        elif type(value) not in (str, bool, int, float, type(None)):
            raise ValueError("Root inputs must contain only JSON-compatible values.")
    check(values, 0)
    # allow_nan=False rejects TOML inf/nan and nonstandard JSON numeric values.
    if len(json.dumps(values, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_INPUT_BYTES:
        raise ValueError("Root flow inputs exceed size limit.")
    return copy.deepcopy(values)


def load_inputs(path: Path | None, overrides: list[str]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    if path is not None:
        if not path.is_file():
            raise ValueError("Flow input file must be a regular file.")
        with path.open("rb") as handle:
            raw = handle.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("Flow input file exceeds size limit.")
        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError(f"Duplicate input key: {key}")
                result[key] = value
            return result
        if path.suffix.lower() == ".toml":
            values = tomllib.loads(raw.decode("utf-8"))
        elif path.suffix.lower() == ".json":
            values = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        else:
            raise ValueError("Flow input file must be TOML or JSON.")
        if not isinstance(values, dict):
            raise ValueError("Flow input file must contain an object.")
    seen: set[str] = set()
    for entry in overrides:
        name, sep, value = entry.partition("=")
        if not sep or not name or name in seen:
            raise ValueError("Each --input must be a unique NAME=VALUE.")
        seen.add(name)
        values[name] = value
    return values


def identity(source: Path, root: Path | None, workspace: Path, inputs: dict[str, Any]) -> str | None:
    if not inputs and (root is None or root == workspace):
        return None
    payload = [str(root or workspace), str(source), _typed_identity_value(inputs)]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _marker(workspace: Path, output: Path, *, create: bool) -> Path:
    relative = output.relative_to(workspace).as_posix()
    # Windows path aliases must address the same marker.
    key = hashlib.sha256(os.path.normcase(relative).encode("utf-8")).hexdigest()
    current = workspace
    for part in Path(DIRECTORY).parts:
        current /= part
        if path_entry_is_symlink_or_reparse(current):
            raise ValueError("Unsafe flow input checkpoint directory.")
        if create:
            current.mkdir(exist_ok=True)
        if current.exists() and not current.is_dir():
            raise ValueError("Invalid flow input checkpoint directory.")
    path = current / (key + ".json")
    if path_entry_is_symlink_or_reparse(path):
        raise ValueError("Unsafe flow input checkpoint marker.")
    return path


def verify_output(workspace: Path, output: Path, fingerprint: bytes) -> None:
    expected = current_identity.get()
    if expected is None:
        return
    path = _marker(workspace, output, create=False)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Invalid marker type.")
            raw = handle.read(1025)
        if len(raw) > 1024:
            raise ValueError("Oversized marker.")
        marker = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Unbound JSON checkpoint {output}; remove it or use a new output path.") from exc
    if marker != {"identity": expected, "sha256": fingerprint.hex()}:
        raise ValueError(f"JSON checkpoint {output} belongs to a different flow invocation or has changed; remove it or use a new output path.")


def record_output(workspace: Path, output: Path | None, is_json: bool, answer: str) -> None:
    expected = current_identity.get()
    if expected is None or output is None or not is_json:
        return
    text = read_existing_output_text(workspace, output, max_bytes=MAX_OUTPUT_BYTES)
    canonical = answer.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if text != canonical:
        raise ValueError("JSON output changed before checkpoint binding.")
    payload = {"identity": expected, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    path = _marker(workspace, output, create=True)
    fd, temporary = tempfile.mkstemp(prefix=".binding-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        if _marker(workspace, output, create=False) != path:
            raise ValueError("Flow input checkpoint marker changed.")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
