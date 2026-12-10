"""Shared configuration for optional adaptive planning."""
from __future__ import annotations

DEFAULT_MAX_PLANNING_TOOL_CALLS = 10


def validate_planning_options(enabled: object, max_tool_calls: object) -> tuple[bool, int]:
    if type(enabled) is not bool:
        raise ValueError("agent.planning_enabled must be a boolean.")
    if type(max_tool_calls) is not int or max_tool_calls < 0:
        raise ValueError("agent.max_planning_tool_calls must be a nonnegative integer.")
    return enabled, max_tool_calls
