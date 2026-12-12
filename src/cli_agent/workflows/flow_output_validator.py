"""Trusted per-answer Python validation using the Flow subprocess protocol."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cli_agent.workflows.flow_python_script import prepare_script_config, run_script

MAX_ERROR_CHARS = 4096


def prepare_validator_config(workspace: Path, config: Any, *, flow_root: Path | None = None) -> dict[str, Any]:
    if not isinstance(config, dict) or set(config) - {
        "path", "interpreter", "args", "timeout_seconds", "retries",
    }:
        raise ValueError("output_validator must be a table with a static path.")
    for key in ("path", "interpreter"):
        if key == "interpreter" and key not in config:
            continue
        value = config.get(key)
        if (not isinstance(value, str) or not value.strip()
                or "${" in value or "\x00" in value):
            raise ValueError(f"output_validator.{key} must be a static nonempty string.")
    args = config.get("args", [])
    if (not isinstance(args, list) or len(args) > 64
            or any(not isinstance(v, str) or "${" in v or "\x00" in v for v in args)):
        raise ValueError("output_validator.args must be a list of static strings.")
    timeout = config.get("timeout_seconds", 30)
    if type(timeout) not in (int, float) or not 1 <= timeout <= 3600:
        raise ValueError("output_validator.timeout_seconds must be in [1, 3600].")
    retries = config.get("retries", 2)
    if type(retries) is not int or not 0 <= retries <= 10:
        raise ValueError("output_validator.retries must be an integer in [0, 10].")
    return prepare_script_config(
        workspace, {**config, "timeout_seconds": timeout, "retries": retries},
        flow_root=flow_root,
    )


async def validate_answer(
    *, workspace: Path, config: dict[str, Any], envelope_json: str,
) -> str | None:
    """Return a rejection diagnostic; infrastructure/protocol errors raise.

    A validator is trusted workspace code, not an LLM tool or a sandbox.
    It must be deterministic and read-only.
    """
    raw = await run_script(
        workspace=workspace, config=config, envelope_json=envelope_json,
    )
    verdict = json.loads(raw)
    if isinstance(verdict, dict) and verdict == {"valid": True} and verdict.get("valid") is True:
        return None
    if (isinstance(verdict, dict) and set(verdict) == {"valid", "error"}
            and verdict["valid"] is False
            and isinstance(verdict["error"], str) and verdict["error"].strip()
            and len(verdict["error"]) <= MAX_ERROR_CHARS):
        return verdict["error"]
    raise ValueError(
        "Invalid output_validator response: expected "
        '{"valid": true} or {"valid": false, "error": "<diagnostic>"}.'
    )
