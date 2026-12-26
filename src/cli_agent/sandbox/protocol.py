"""Versioned JSON/HTTPS sandbox contract shared with trusted executors."""
from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Mapping, Sequence

from cli_agent.sandbox.runtime import (
    ExecutionResult, SandboxError, MAX_FILES, MAX_FILE_BYTES,
    MAX_TRANSFER_BYTES, MAX_LOG_BYTES, safe_relative_path, validate_file_mapping,
)
from cli_agent.settings.sandbox_config import RuntimeConfig

SCHEMA = "cli-agent.sandbox.v1"
MAX_WIRE_BYTES = 48_000_000


def wire_json(value: dict) -> bytes:
    try:
        raw = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    except (ValueError, TypeError, UnicodeError) as exc:
        raise SandboxError("Invalid sandbox protocol data.") from exc
    if len(raw) > MAX_WIRE_BYTES:
        raise SandboxError("Sandbox protocol message exceeds quota.")
    return raw


def parse_wire(raw: bytes) -> dict:
    if len(raw) > MAX_WIRE_BYTES:
        raise SandboxError("Sandbox protocol message exceeds quota.")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise SandboxError("Duplicate sandbox protocol key.")
            result[key] = value
        return result

    try:
        result = json.loads(raw, object_pairs_hook=pairs)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise SandboxError("Invalid sandbox protocol JSON.") from exc
    if not isinstance(result, dict):
        raise SandboxError("Invalid sandbox protocol message.")
    return result


def encode_files(files: Mapping[str, bytes]) -> dict[str, str]:
    validate_file_mapping(files)
    return {name: base64.b64encode(data).decode("ascii") for name, data in files.items()}


def decode_files(values: object) -> dict[str, bytes]:
    if not isinstance(values, dict) or len(values) > MAX_FILES:
        raise SandboxError("Invalid sandbox file mapping.")
    result = {}
    total = 0
    for name, value in values.items():
        safe_relative_path(name)
        if not isinstance(value, str) or len(value) > 4 * ((MAX_FILE_BYTES + 2) // 3):
            raise SandboxError("Sandbox file exceeds quota.")
        try:
            data = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise SandboxError("Invalid sandbox file encoding.") from exc
        total += len(data)
        if len(data) > MAX_FILE_BYTES or total > MAX_TRANSFER_BYTES:
            raise SandboxError("Sandbox file quota exceeded.")
        result[name] = data
    validate_file_mapping(result)
    return result


def validate_argv(argv: object) -> list[str]:
    if (not isinstance(argv, (list, tuple)) or not 1 <= len(argv) <= 128
            or any(not isinstance(arg, str) or len(arg) > 65536 or "\x00" in arg for arg in argv)
            or not argv[0].startswith("/")):
        raise SandboxError("Invalid sandbox command.")
    return list(argv)


def request_payload(runtime: RuntimeConfig, argv: Sequence[str], files: Mapping[str, bytes]) -> dict:
    if (not isinstance(runtime.profile, str)
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", runtime.profile)
            or len(runtime.profile) > 64 or type(runtime.network_enabled) is not bool):
        raise SandboxError("Invalid remote sandbox profile.")
    return {
        "schema": SCHEMA, "profile": runtime.profile,
        "argv": validate_argv(argv), "files": encode_files(files),
        "network_enabled": runtime.network_enabled,
        "limits": {key: getattr(runtime, key) for key in
                   ("timeout_seconds", "memory_mb", "cpus", "pids", "storage_mb")},
    }


def _result_fields(exit_code, stdout, stderr) -> None:
    if type(exit_code) is not int or not 0 <= exit_code <= 255:
        raise SandboxError("Invalid sandbox execution result.")
    for log in (stdout, stderr):
        if not isinstance(log, str) or len(log) > MAX_LOG_BYTES:
            raise SandboxError("Invalid sandbox execution result.")
        # JSON may contain escaped lone surrogates. Reject them before a
        # tool result reaches the model client's strict UTF-8 encoder.
        try:
            encoded = log.encode("utf-8")
        except UnicodeEncodeError:
            raise SandboxError("Invalid sandbox execution result.") from None
        if len(encoded) > 3 * MAX_LOG_BYTES:
            raise SandboxError("Invalid sandbox execution result.")


def result_payload(result: ExecutionResult) -> dict:
    _result_fields(result.exit_code, result.stdout, result.stderr)
    if result.exit_code and result.files:
        raise SandboxError("Failed sandbox execution must not export files.")
    return {"schema": SCHEMA, "exit_code": result.exit_code, "stdout": result.stdout,
            "stderr": result.stderr, "files": encode_files(result.files)}


def decode_result(value: dict) -> ExecutionResult:
    if set(value) != {"schema", "exit_code", "stdout", "stderr", "files"} or value["schema"] != SCHEMA:
        raise SandboxError("Invalid sandbox response schema.")
    _result_fields(value["exit_code"], value["stdout"], value["stderr"])
    files = decode_files(value["files"])
    if value["exit_code"] and files:
        raise SandboxError("Failed sandbox execution must not export files.")
    return ExecutionResult(value["exit_code"], value["stdout"], value["stderr"], files)
