"""Shared Knowledge reentry state and legacy SDK output validation."""
from __future__ import annotations

import json
from typing import Any

from cli_agent.context.agent_knowledge_support import tool_result_text as tool_result_text

MAX_COVERED_ASPECTS = 12
MAX_OPEN_QUESTIONS = 8
MAX_PRIOR_SOURCE_REFS = 128
MAX_PRIOR_SOURCE_CHARS = 32_000


def _validate_coverage(selection: dict[str, Any]) -> str | None:
    """Coverage is advisory model output, never a proof of repository completeness."""
    coverage = selection.get("coverage", "unknown")
    if not isinstance(coverage, str) or coverage not in {"complete", "partial", "unknown"}:
        return "coverage must be complete, partial, or unknown."
    aspects = selection.get("covered_aspects", [])
    if (not isinstance(aspects, list) or len(aspects) > MAX_COVERED_ASPECTS
            or not all(isinstance(item, str) and 0 < len(item.strip()) <= 240
                       and len(item) <= 240 for item in aspects)):
        return "covered_aspects must contain at most 12 nonempty strings of at most 240 characters."
    questions = selection.get("open_questions", [])
    if not isinstance(questions, list) or len(questions) > MAX_OPEN_QUESTIONS:
        return "open_questions must be a list of at most 8 questions."
    for item in questions:
        if not isinstance(item, dict) or set(item) != {"question", "reason", "priority"}:
            return "Each open question requires question, reason, and priority."
        for name, limit in (("question", 1000), ("reason", 400)):
            value = item[name]
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                return f"Each open question needs a nonempty {name} of at most {limit} characters."
        if item["priority"] not in ("high", "medium", "low"):
            return "Open question priority must be high, medium, or low."
    if coverage == "complete" and questions:
        return "Complete coverage cannot have open questions."
    if selection.get("found_content") is False and coverage == "complete":
        return "A negative selection cannot claim complete coverage."
    if selection.get("found_content") is False and aspects:
        return "A negative selection cannot claim covered aspects."
    if selection.get("reason_code") == "not_applicable" and questions:
        return "An unrelated request cannot have open research questions."
    return None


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
