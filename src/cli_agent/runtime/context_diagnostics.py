"""Shared LLM Context snapshots for the UI and private diagnostic exports."""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def checkpoint_context(agent: Any, event: str) -> None:
    """Notify an opt-in CLI debug sink after host-owned lifecycle transitions."""
    callback = getattr(agent, "_debug_context_checkpoint", None)
    if callback is not None:
        try:
            callback(event)
        except Exception as exc:
            # Diagnostic IO must not change model/tool execution or mask cancellation.
            logger.warning("Debug checkpoint failed event=%s error_type=%s", event, type(exc).__name__)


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
