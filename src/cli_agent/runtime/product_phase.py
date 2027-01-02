"""Product phase runner and effect dispatcher.

Owns the product-specific rules that wrap the native Pydantic AI graph:
batch reservation, evidence/plan/sub-run/publish dispatch, knowledge
finalization and tool-call budgets. The native graph (ProductPhase in
native/runtime.py) owns the model/tool iteration itself.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from cli_agent.native.tool_results import record_tool_result
from cli_agent.runtime.context_diagnostics import checkpoint_context
from cli_agent.runtime.debug_trace import trace_event
from cli_agent.security.tool_arguments import parse_tool_arguments
from cli_agent.runtime.agent_tool_calls import process_tool_calls
from cli_agent.runtime.knowledge_diagnostics import knowledge_stage
from cli_agent.state.sub_runs import START_SUB_RUN, execute_sub_run
from cli_agent.state.plan import COMPLETE_PLAN_STEP_TOOL_NAME, CREATE_PLAN_TOOL_NAME, PLAN_TOOL_NAME, PLAN_TOOL_NAMES, PlanValidationError
from cli_agent.evidence.capability import (
    ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME, REMOVE_EVIDENCE_TOOL_NAME, GET_SOURCE_TOOL_NAME,
)
from cli_agent.platform.artifact_publication import PUBLISH_TOOL_NAME, register_artifact
from cli_agent.platform.telemetry import traced_model_loop

logger = logging.getLogger("cli_agent.runtime.product_phase")


def _assign_tool_call_ids(
    message: dict[str, Any],
    previous_messages: list[dict[str, Any]],
    *,
    reserved_ids: set[str] | None = None,
) -> None:
    """Give id-less provider calls stable per-run IDs before execution.

    Source IDs must identify a single assistant call, even when a provider
    omits IDs or accidentally reuses one from a previous response.
    """
    tool_calls = message.get("tool_calls")
    if not isinstance(tool_calls, list):
        return
    used_ids = {
        call["id"]
        for prior in previous_messages
        if prior.get("role") == "assistant"
        for call in prior.get("tool_calls", [])
        if isinstance(call, dict)
        and isinstance(call.get("id"), str)
        and call["id"]
    }
    used_ids.update(
        prior["tool_call_id"]
        for prior in previous_messages
        if prior.get("role") == "tool"
        and isinstance(prior.get("tool_call_id"), str)
    )
    used_ids.update(reserved_ids or ())
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id.strip() or call_id in used_ids:
            call_id = f"call_{uuid.uuid4().hex}"
            while call_id in used_ids:
                call_id = f"call_{uuid.uuid4().hex}"
            call["id"] = call_id
        used_ids.add(call_id)
        # The internal model history uses the OpenAI function-call envelope,
        # even if the provider's native format omits the type.
        call.setdefault("type", "function")


@dataclass
class PhaseRunState:
    tool_calls: int = 0


# Product-owned handlers remain behind native deferral: their ordering is
# part of the public batch contract (backend, plan, sub-run, publish, UI).
async def _update_plan(agent, raw_arguments, messages, call_id, *, allow_completion=True):
    return await _apply_plan(agent, raw_arguments, operation="update", allow_completion=allow_completion)


async def _create_plan(agent, raw_arguments, messages, call_id, *, allow_completion=True):
    return await _apply_plan(agent, raw_arguments, operation="create", allow_completion=allow_completion)

async def _complete_plan_step(agent, raw_arguments, messages, call_id, *, allow_completion=True):
    return await _apply_plan(agent, raw_arguments, operation="complete", allow_completion=allow_completion)


async def _apply_plan(agent, raw_arguments, *, operation, allow_completion):
    evidence = agent._evidence_state
    try:
        args = parse_tool_arguments(raw_arguments)
        options = {
            "validation_required": getattr(agent, "_evidence_validation_enabled", False),
            "allow_completion": allow_completion,
        }
        if operation == "complete":
            result = evidence.complete_plan_step(args, **options)
        else:
            result = evidence.update_plan(args, operation=operation, **options)
        return "success", json.dumps(result, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        details = exc.details if isinstance(exc, PlanValidationError) else {}
        return "error", json.dumps({"status": "error", "error": str(exc)[:1800],
                                    **details,
                                    "plan": evidence.compact_plan(evidence.plan)}, ensure_ascii=False)


async def _start_sub_run(agent, raw_arguments, messages, call_id):
    try:
        args = parse_tool_arguments(raw_arguments)
        result = await execute_sub_run(agent, args, coordinator_messages=messages)
        return "success", json.dumps(result, ensure_ascii=False)
    except (ValueError, RuntimeError, TypeError) as exc:
        return "error", json.dumps({"status": "failed", "error": str(exc)[:1200]}, ensure_ascii=False)


async def _publish_artifact(agent, raw_arguments, messages, call_id):
    try:
        args = parse_tool_arguments(raw_arguments)
        if set(args) != {"path", "filename"}:
            raise ValueError("path und filename sind erforderlich.")
        artifact_id, published = register_artifact(
            agent._result_artifacts, args["path"], args["filename"],
        )
        callback = getattr(agent, "event_callback", None)
        if callback is not None:
            await callback("artifact_published", {
                "call_id": call_id, "id": artifact_id, "path": published.path,
                "filename": published.filename, "mime_type": published.mime_type,
            })
        return "success", "Download published: " + published.filename
    except (ValueError, RuntimeError, OSError) as exc:
        return "error", "Could not publish download: " + str(exc)[:500]


def _bounded_plan_args(raw_args):
    try:
        if isinstance(raw_args, str) and len(raw_args.encode("utf-8")) > 32768:
            return False
        return len(json.dumps(parse_tool_arguments(raw_args), ensure_ascii=False, allow_nan=False).encode("utf-8")) <= 32768
    except (ValueError, TypeError, RecursionError):
        return False


async def _run_internal_effect(agent, call, messages, phase, handler, *, allow_plan_completion=True):
    """Common lifecycle, diagnostics and native return metadata."""
    call_id = call["id"]
    function = call["function"]
    name = function["name"]
    raw_args = function.get("arguments")
    callback = getattr(agent, "event_callback", None)
    if callback is not None:
        await callback("tool_started", {"call_id": call_id, "tool": name})
    trace_event(agent, "tool.requested", phase=phase, tool=name, call_id=call_id, arguments=raw_args)
    recorder = getattr(agent, "_sdk_tool_argument_recorder", None)
    if recorder is not None:
        recorder(call_id, raw_args)
    if name in PLAN_TOOL_NAMES:
        status, content = await handler(agent, raw_args, messages, call_id, allow_completion=allow_plan_completion)
    else:
        status, content = await handler(agent, raw_args, messages, call_id)
    trace_event(agent, "tool.result", phase=phase, tool=name, call_id=call_id, result=content, status=status)
    if name in PLAN_TOOL_NAMES and (
        (name == PLAN_TOOL_NAME and status == "success") or not _bounded_plan_args(raw_args)
    ):
        # Successful patches are reflected in current plan state. Keep the
        # bounded creation and completion calls as schema-valid examples.
        function["arguments"] = {}
    result = {"role": "tool", "tool_call_id": call_id, "content": content}
    record_tool_result(agent, result, name, success=status == "success")
    messages.append(result)
    if callback is not None:
        await callback("tool_finished", {"call_id": call_id, "tool": name, "status": status})


def _partition_effects(agent, phase, tool_calls, *, internal_handlers=None):
    """Classify once; product names cannot be shadowed by frontend tools."""
    from cli_agent.interfaces.ag_ui_frontend_tools import FrontendToolCall

    handlers = {}
    if phase in {"main", "sub"} and getattr(agent, "_evidence_state", None) is not None:
        handlers[CREATE_PLAN_TOOL_NAME] = _create_plan
        handlers[PLAN_TOOL_NAME] = _update_plan
        handlers[COMPLETE_PLAN_STEP_TOOL_NAME] = _complete_plan_step
    if phase == "main":
        handlers.update({START_SUB_RUN: _start_sub_run, PUBLISH_TOOL_NAME: _publish_artifact})
    handlers.update(internal_handlers or {})
    frontend_names = (
        set(getattr(agent, "_agui_frontend_tools", {}) or {}) - set(handlers) - {
            *PLAN_TOOL_NAMES, ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME,
            REMOVE_EVIDENCE_TOOL_NAME, GET_SOURCE_TOOL_NAME, PUBLISH_TOOL_NAME, START_SUB_RUN,
        } if phase == "main" else set()
    )
    internal = {name: [] for name in handlers}
    plan_calls = []
    backend = []
    frontend = []
    for call in tool_calls:
        function = call["function"]
        name = function["name"]
        if name in handlers:
            if name in PLAN_TOOL_NAMES:
                # Plan operations are order-dependent. Preserve
                # their relative order while keeping plans before delegation.
                plan_calls.append((handlers[name], [call]))
            else:
                internal[name].append(call)
        elif name in frontend_names:
            raw = function.get("arguments")
            args = parse_tool_arguments(raw)
            frontend.append(FrontendToolCall(
                id=str(call.get("id") or uuid.uuid4().hex),
                name=name, arguments=raw if isinstance(raw, str) else json.dumps(args, ensure_ascii=False),
            ))
        else:
            backend.append(call)
    return backend, plan_calls + [(handlers[name], calls) for name, calls in internal.items()
                                  if name not in PLAN_TOOL_NAMES], frontend


async def dispatch_batch(agent, *, message, messages, tool_calls, routes,
                         enabled_server_names, max_tool_calls, phase, knowledge_state,
                         state,
                         transient_rejections, allow_plan_completion=True, internal_handlers=None):
    """Dispatch one already admitted batch at the product effect boundary.

    The native framework owns iteration and deferred requests/results. Keep
    atomic batch limits and backend-before-frontend handoff here.
    """
    if state.tool_calls + len(tool_calls) > max_tool_calls:
        raise RuntimeError(f"Abbruch in Phase {phase!r} nach {max_tool_calls} Tool-Aufrufen.")
    # The complete assistant response is the dependency barrier. Native
    # evidence tools may execute outside this external effect dispatcher.
    mutations = {ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME, REMOVE_EVIDENCE_TOOL_NAME}
    allow_plan_completion = allow_plan_completion and not any(
        call.get("function", {}).get("name") in mutations for call in message.get("tool_calls", [])
    )
    backend, internal, frontend = _partition_effects(
        agent, phase, tool_calls, internal_handlers=internal_handlers,
    )
    state.tool_calls += len(frontend)
    if phase == "knowledge":
        knowledge_stage(agent, "tool_execution")
    calls = await process_tool_calls(
        agent, assistant_message=message, messages=messages, tool_calls=backend,
        routes=routes, enabled_server_names=enabled_server_names, max_tool_calls=max_tool_calls,
        phase=phase, knowledge_state=knowledge_state,
        calls=state.tool_calls,
        transient_rejections=transient_rejections,
    )
    if phase == "knowledge":
        knowledge_stage(agent, "tool_finished")
    state.tool_calls = calls
    for handler, group in internal:
        for call in group:
            state.tool_calls += 1
            await _run_internal_effect(agent, call, messages, phase, handler,
                                       allow_plan_completion=allow_plan_completion)
    if frontend:
        from cli_agent.interfaces.ag_ui_frontend_tools import FrontendToolHandoff
        raise FrontendToolHandoff(frontend, message)


@traced_model_loop
async def run_product_phase(
    agent, *, messages, tools, routes, enabled_server_names, max_tool_calls,
    phase, knowledge_state=None, run_state=None,
    reserved_tool_call_ids=None,
):
    """Run one product phase on the native Pydantic AI graph.

The native ProductPhase owns model/tool iteration. This function is the
product entry point that applies cli-agent's batch reservation, evidence,
plan, sub-run, publish and budget rules before any side effect.
"""
    from cli_agent.native.runtime import create_product_phase

    runner = create_product_phase(
        agent, messages=messages, tools=tools, routes=routes,
        enabled_server_names=enabled_server_names, max_tool_calls=max_tool_calls,
        phase=phase, knowledge_state=knowledge_state,
        state=run_state or PhaseRunState(),
        reserved_tool_call_ids=reserved_tool_call_ids,
    )
    if phase == "main":
        checkpoint_context(agent, "main.started")
    try:
        return await runner.run()
    finally:
        if phase == "main":
            checkpoint_context(agent, "main.finished")
