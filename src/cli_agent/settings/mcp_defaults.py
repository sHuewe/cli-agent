"""Defaults and validation for MCP operation configuration."""
from __future__ import annotations

import math

DEFAULT_MCP_TOOL_TIMEOUT_SECONDS = 600.0


def validate_mcp_tool_timeout(value: object) -> float:
    """Require a finite, strictly positive duration in seconds."""
    if type(value) not in (int, float):
        raise ValueError("agent.mcp_tool_timeout must be a finite positive number of seconds.")
    try:
        seconds = float(value)
    except OverflowError as exc:
        raise ValueError("agent.mcp_tool_timeout must be a finite positive number of seconds.") from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("agent.mcp_tool_timeout must be a finite positive number of seconds.")
    return seconds
