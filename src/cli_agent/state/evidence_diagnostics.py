"""Product-owned evidence diagnostic history and task reset."""
from __future__ import annotations

from typing import Any

MAX_CLEANUP_DIAGNOSTIC_RUNS = 20


def conversation_history_for_cleanup(history: list[dict[str, Any]], question: str) -> list[dict[str, str]]:
    """Retain only user requests and final assistant answers, excluding tool traffic."""
    result: list[dict[str, str]] = []
    for message in history:
        if not isinstance(message, dict):
            continue
        role, content = message.get("role"), message.get("content")
        if role not in {"user", "assistant"} or not isinstance(content, str) or not content.strip():
            continue
        if message.get("tool_calls") or message.get("tool_call_id"):
            continue
        if content.startswith(("[cli-agent evidence state:", "External reference context for the following user request.", "Externer Referenzkontext für die nachfolgende Benutzeranfrage.")):
            continue
        result.append({"role": role, "content": content})
    result.append({"role": "user", "content": question})
    return result


def reset_cleanup_tracking(agent: Any, question: str) -> None:
    """A fresh user task keeps prior evidences, but resets diagnostic history."""
    agent._cleanup_question = question
    agent._cleanup_runs = []
    agent._evidence_validation_runs = []
