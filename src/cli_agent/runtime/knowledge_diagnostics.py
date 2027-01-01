"""Session-local diagnostics for the authenticated working-context viewer.

Keep only the latest model request per Knowledge invocation, not a copy of
every growing context. Never add these snapshots to prompts; only an explicit
CLI debug export may persist them.
"""
from __future__ import annotations

import copy
from time import monotonic
from typing import Any

from cli_agent.runtime.context_diagnostics import checkpoint_context
from cli_agent.state.message_visibility import messages_for_model


def clear_knowledge_contexts(agent: Any) -> None:
    agent._knowledge_context_runs = []
    agent._active_knowledge_context = None


def start_knowledge_context(agent: Any, *, backend: str) -> None:
    runs = getattr(agent, "_knowledge_context_runs", None)
    if runs is None:
        runs = agent._knowledge_context_runs = []
    number = getattr(agent, "_knowledge_reentry_calls", 0)
    run = {
        "id": f"knowledge-{len(runs) + 1}",
        "backend": backend,
        "origin": ("planning" if getattr(agent, "_planning_active", False)
                   else "reentry" if number else "initial"),
        "reentry_number": number,
        "status": "running",
        "stage": "root_index" if backend == "okf" else "initial_search",
        "reason": None,
        "error_type": None,
        "model_call_count": 0,
        "model_request_status": "not_started",
        "model_duration_ms": None,
        "model_error_types": [],
        "messages": [],
        "tools": [],
        "last_response": None,
        "response_schema": None,
        "duration_ms": None,
        "_started": monotonic(),
        "_model_started": None,
    }
    runs.append(run)
    agent._active_knowledge_context = run
    checkpoint_context(agent, "knowledge.started")


def knowledge_stage(agent: Any, stage: str) -> None:
    run = getattr(agent, "_active_knowledge_context", None)
    if run is not None:
        run["stage"] = stage


def _exception_types(error: BaseException) -> list[str]:
    result = []
    current: BaseException | None = error
    while current is not None and len(result) < 8:
        result.append(type(current).__name__)
        current = current.__cause__ or (
            current.__context__ if not current.__suppress_context__ else None
        )
    return result


def start_knowledge_model_request(
    agent: Any, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
    *, response_schema: dict[str, Any] | None = None,
) -> None:
    run = getattr(agent, "_active_knowledge_context", None)
    if run is None:
        return
    # These are the projected messages and actual offered tools passed to chat,
    # including temporary recovery guidance and selection-only restrictions.
    run.update(
        stage="model_request",
        model_call_count=run["model_call_count"] + 1,
        model_request_status="running",
        model_duration_ms=None,
        model_error_types=[],
        messages=copy.deepcopy(messages),
        tools=copy.deepcopy(tools),
        last_response=None,
        response_schema=copy.deepcopy(response_schema),
        _model_started=monotonic(),
    )


def finish_knowledge_model_request(
    agent: Any, *, response: dict[str, Any] | None = None,
    error: BaseException | None = None,
) -> None:
    run = getattr(agent, "_active_knowledge_context", None)
    if run is None or run["model_request_status"] != "running":
        return
    run["model_duration_ms"] = int((monotonic() - run["_model_started"]) * 1000)
    run["_model_started"] = None
    if error is not None:
        run["model_request_status"] = "failed"
        run["model_error_types"] = _exception_types(error)
    else:
        run["model_request_status"] = "completed"
        run["stage"] = "model_response"
        if response is not None:
            visible = messages_for_model([response])
            run["last_response"] = visible[0] if visible else None


def finish_knowledge_context(
    agent: Any, *, status: str, reason: str, error_type: str | None = None,
) -> None:
    run = getattr(agent, "_active_knowledge_context", None)
    if run is None:
        return
    run.update(
        status=status,
        reason=reason,
        error_type=error_type,
        duration_ms=int((monotonic() - run["_started"]) * 1000),
    )
    agent._active_knowledge_context = None
    checkpoint_context(agent, "knowledge.finished")


def knowledge_context_snapshots(agent: Any) -> list[dict[str, Any]]:
    now = monotonic()
    snapshots = []
    for run in getattr(agent, "_knowledge_context_runs", []):
        public = {key: value for key, value in run.items() if not key.startswith("_")}
        if run["status"] == "running":
            public["duration_ms"] = int((now - run["_started"]) * 1000)
        if run["_model_started"] is not None:
            public["model_duration_ms"] = int((now - run["_model_started"]) * 1000)
        snapshots.append(copy.deepcopy(public))
    return snapshots
