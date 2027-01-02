"""Shared Knowledge reentry state."""
from __future__ import annotations

import json
from typing import Any

from cli_agent.context.agent_knowledge_support import tool_result_text as tool_result_text

MAX_PRIOR_SOURCE_REFS = 128
MAX_PRIOR_SOURCE_CHARS = 32_000


def reset_knowledge_reentry_context(agent: Any, prompt: str | None = None) -> None:
    agent._knowledge_original_request = prompt
    agent._knowledge_selected_sources = {}
    agent._knowledge_sources_truncated = False


def remember_knowledge_sources(agent: Any, result: str | None) -> None:
    """Remember only host-assembled source identifiers, not source content."""
    if result is None:
        return
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return
    if not isinstance(payload, dict) or payload.get("found_content") is not True:
        return
    records = payload.get("content")
    if not isinstance(records, list):
        return
    sources = getattr(agent, "_knowledge_selected_sources", None)
    if sources is None:
        sources = agent._knowledge_selected_sources = {}
    backend = payload.get("backend", "okf")
    if backend not in {"generic", "chroma"}:
        backend = "okf"
    field = "id" if backend in {"generic", "chroma"} else "concept"
    for record in records:
        if not isinstance(record, dict):
            continue
        identifier = record.get(field)
        if isinstance(identifier, str) and 0 < len(identifier) <= 2048:
            key = (backend, identifier)
            if key in sources:
                continue
            if (len(sources) >= MAX_PRIOR_SOURCE_REFS
                    or sum(len(item[1]) for item in sources) + len(identifier) > MAX_PRIOR_SOURCE_CHARS):
                agent._knowledge_sources_truncated = True
                break
            sources[key] = {"backend": backend, field: identifier}


def knowledge_reentry_context(agent: Any) -> dict[str, Any]:
    if not getattr(agent, "_knowledge_reentry_calls", 0):
        return {}
    original = getattr(agent, "_knowledge_original_request", None)
    return {
        "reentry_context": {
            "original_user_request": original[:8000] if isinstance(original, str) else None,
            "original_request_truncated": isinstance(original, str) and len(original) > 8000,
            "previously_selected_sources": list(getattr(agent, "_knowledge_selected_sources", {}).values()),
            "previously_selected_sources_truncated": getattr(agent, "_knowledge_sources_truncated", False),
        },
    }
