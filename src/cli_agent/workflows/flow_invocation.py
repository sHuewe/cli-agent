"""Root input resolution and compact checkpoint invocation identity."""
from __future__ import annotations

import contextvars
import copy
import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any

from cli_agent.workflows.flow_compact_checkpoints import _typed_identity_value

MAX_INPUT_BYTES = 1_000_000
MAX_INPUT_DEPTH = 32
MAX_INPUT_NODES = 100_000
current_identity: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "flow_root_invocation_identity", default=None,
)


def validate_inputs(
    names: tuple[str, ...], values: dict[str, Any] | None,
    *, defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    values = {} if values is None else values
    if not isinstance(values, dict) or not all(type(key) is str for key in values):
        raise ValueError("Root flow inputs must be an object with string keys.")
    values = {**(defaults or {}), **values}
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


def validate_defaults(names: tuple[str, ...], defaults: Any) -> dict[str, Any]:
    """Validate a partial set of literal defaults at definition load time."""
    if not isinstance(defaults, dict) or not all(type(key) is str for key in defaults):
        raise ValueError("input_defaults must be a table with string keys.")
    unknown = set(defaults) - set(names)
    if unknown:
        raise ValueError("Unknown input_defaults: " + ", ".join(sorted(unknown)))
    return validate_inputs(tuple(defaults), defaults)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate input key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON input constant: {value}")


def load_inputs(
    path: Path | None, overrides: list[str], json_overrides: list[str] | None = None,
) -> dict[str, Any]:
    values: dict[str, Any] = {}
    if path is not None:
        if not path.is_file():
            raise ValueError("Flow input file must be a regular file.")
        with path.open("rb") as handle:
            raw = handle.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("Flow input file exceeds size limit.")
        if path.suffix.lower() == ".toml":
            values = tomllib.loads(raw.decode("utf-8"))
        elif path.suffix.lower() == ".json":
            values = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        else:
            raise ValueError("Flow input file must be TOML or JSON.")
        if not isinstance(values, dict):
            raise ValueError("Flow input file must contain an object.")
    seen: set[str] = set()
    for typed, entries in ((False, overrides), (True, json_overrides or [])):
        for entry in entries:
            name, sep, value = entry.partition("=")
            if not sep or not name or name in seen:
                raise ValueError("Each --input/--input-json must be a unique NAME=VALUE.")
            seen.add(name)
            if typed:
                if len(value.encode("utf-8")) > MAX_INPUT_BYTES:
                    raise ValueError("JSON input exceeds size limit.")
                values[name] = json.loads(value, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
            else:
                values[name] = value
    return values


def identity(source: Path, root: Path | None, workspace: Path, inputs: dict[str, Any]) -> str | None:
    if not inputs and (root is None or root == workspace):
        return None
    payload = [str(root or workspace), str(source), _typed_identity_value(inputs)]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
