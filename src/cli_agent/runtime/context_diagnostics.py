"""Shared LLM Context snapshots for the UI and private diagnostic exports."""
from __future__ import annotations

from typing import Any

def phase_context_snapshot(agent: Any, *, messages: list | None = None) -> dict[str, Any]:
    """The same phase/run snapshots as the LLM Context UI, including tool visibility."""
    def snapshot(name: str, default: Any) -> Any:
        method = getattr(agent, name, None)
        return method() if callable(method) else default

    return {
        "messages": snapshot("working_messages_snapshot", []) if messages is None else messages,
        "sub_runs": snapshot("sub_run_snapshots", []),
        "planning_run": snapshot("planning_run_snapshot", None),
        "knowledge_runs": snapshot("knowledge_run_snapshots", []),
        "cleanup_runs": snapshot("cleanup_run_snapshots", []),
        "evidence_validation_runs": snapshot("evidence_validation_run_snapshots", []),
        "working_tools": snapshot("working_tools_snapshot", []),
        "working_tool_discovery": snapshot("working_tool_discovery_snapshot", None),
    }
