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
from cli_agent.runtime.debug_trace import trace_event
from cli_agent.security.tool_arguments import parse_tool_arguments
from cli_agent.runtime.agent_tool_calls import process_tool_calls
from cli_agent.runtime.knowledge_diagnostics import knowledge_stage
from cli_agent.runtime.agent_prompts import KNOWLEDGE_FINALIZATION_GUIDANCE
from cli_agent.state.sub_runs import START_SUB_RUN, execute_sub_run
from cli_agent.state.plan import PLAN_TOOL_NAME
from cli_agent.evidence.capability import (
    ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME, REMOVE_EVIDENCE_TOOL_NAME,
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
async def _update_plan(agent, raw_arguments, messages, call_id):
    evidence = agent._evidence_state
    try:
        args = parse_tool_arguments(raw_arguments)
        return "success", json.dumps(evidence.update_plan(args), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        return "error", json.dumps({"status": "error", "error": str(exc)[:1800],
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


async def _run_internal_effect(agent, call, messages, phase, handler):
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
    status, content = await handler(agent, raw_args, messages, call_id)
    trace_event(agent, "tool.result", phase=phase, tool=name, call_id=call_id, result=content, status=status)
    if name == PLAN_TOOL_NAME:
        # Keep the canonical protocol pair, not the potentially large payload.
        function["arguments"] = {}
    result = {"role": "tool", "tool_call_id": call_id, "content": content}
    record_tool_result(agent, result, name, success=status == "success")
    messages.append(result)
    if callback is not None:
        await callback("tool_finished", {"call_id": call_id, "tool": name, "status": status})


def _partition_effects(agent, phase, tool_calls):
    """Classify once; product names cannot be shadowed by frontend tools."""
    from cli_agent.interfaces.ag_ui_frontend_tools import FrontendToolCall

    handlers = {}
    if phase in {"main", "sub"} and getattr(agent, "_evidence_state", None) is not None:
        handlers[PLAN_TOOL_NAME] = _update_plan
    if phase == "main":
        handlers.update({START_SUB_RUN: _start_sub_run, PUBLISH_TOOL_NAME: _publish_artifact})
    frontend_names = (
        set(getattr(agent, "_agui_frontend_tools", {}) or {}) - {
            PLAN_TOOL_NAME, ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME,
            REMOVE_EVIDENCE_TOOL_NAME, PUBLISH_TOOL_NAME, START_SUB_RUN,
        } if phase == "main" else set()
    )
    internal = {name: [] for name in handlers}
    backend = []
    frontend = []
    for call in tool_calls:
        function = call["function"]
        name = function["name"]
        if name in handlers:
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
    return backend, [(handlers[name], calls) for name, calls in internal.items()], frontend


def _knowledge_limit_notice(messages, knowledge_state, max_concept_reads):
    knowledge_state.retrieval_limited = True
    knowledge_state.limit_reason = ("context_budget" if knowledge_state.chroma_budget_exhausted
                                    else "concept_budget")
    valid_tokens = {token: document["path"] for token, document in knowledge_state.concepts.items()}
    if knowledge_state.chroma_budget_exhausted:
        notice = (
            "The cumulative Chroma context budget has been reached. "
            "Do not call more tools. Select only relevant, already registered chunk tokens: "
        )
    else:
        notice = (
            "The configured limit of "
            f"{max_concept_reads} read concepts has been reached. "
            "Do not call more tools. Select only materially useful agent tokens: "
        )
    messages.append({"role": "user", "content": notice + json.dumps(valid_tokens, ensure_ascii=False)
                     + ". Return only the required final JSON object. " + KNOWLEDGE_FINALIZATION_GUIDANCE})
    logger.info("knowledge_concept_limit_reached limit=%d", max_concept_reads)


async def dispatch_batch(agent, *, message, messages, tool_calls, routes,
                         enabled_server_names, max_tool_calls, phase, knowledge_state,
                         max_concept_reads, state, knowledge_selection_only_mode,
                         transient_rejections):
    """Dispatch one already admitted batch at the product effect boundary.

    The native framework owns iteration and deferred requests/results. Keep
    atomic batch limits and backend-before-frontend handoff here.
    """
    if state.tool_calls + len(tool_calls) > max_tool_calls:
        raise RuntimeError(f"Abbruch in Phase {phase!r} nach {max_tool_calls} Tool-Aufrufen.")
    backend, internal, frontend = _partition_effects(agent, phase, tool_calls)
    state.tool_calls += len(frontend)
    if phase == "knowledge":
        knowledge_stage(agent, "tool_execution")
    calls, concept_limit = await process_tool_calls(
        agent, assistant_message=message, messages=messages, tool_calls=backend,
        routes=routes, enabled_server_names=enabled_server_names, max_tool_calls=max_tool_calls,
        phase=phase, knowledge_state=knowledge_state, max_concept_reads=max_concept_reads,
        calls=state.tool_calls, knowledge_selection_only_mode=knowledge_selection_only_mode,
        transient_rejections=transient_rejections,
    )
    if phase == "knowledge":
        knowledge_stage(agent, "tool_finished")
    state.tool_calls = calls
    for handler, group in internal:
        for call in group:
            state.tool_calls += 1
            await _run_internal_effect(agent, call, messages, phase, handler)
    if frontend:
        from cli_agent.interfaces.ag_ui_frontend_tools import FrontendToolHandoff
        raise FrontendToolHandoff(frontend, message)
    if concept_limit and knowledge_state is not None:
        _knowledge_limit_notice(messages, knowledge_state, max_concept_reads)
        return True
    return knowledge_selection_only_mode


@traced_model_loop
async def run_product_phase(
    agent, *, messages, tools, routes, enabled_server_names, max_tool_calls,
    phase, knowledge_state=None, max_concept_reads=None, run_state=None,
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
        max_concept_reads=max_concept_reads, state=run_state or PhaseRunState(),
        reserved_tool_call_ids=reserved_tool_call_ids,
    )
    return await runner.run()

