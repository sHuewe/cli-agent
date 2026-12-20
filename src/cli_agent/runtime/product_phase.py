"""Product phase runner and effect dispatcher.

Owns the product-specific rules that wrap the native Pydantic AI graph:
batch reservation, evidence/plan/sub-run/publish dispatch, knowledge
finalization and tool-call budgets. The native graph (ProductPhase in
native/runtime.py) owns the model/tool iteration itself.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from cli_agent.runtime.debug_trace import trace_event
from cli_agent.security.tool_arguments import parse_tool_arguments
from cli_agent.runtime.agent_tool_calls import process_tool_calls
from cli_agent.runtime.knowledge_diagnostics import knowledge_stage
from cli_agent.runtime.agent_prompts import KNOWLEDGE_FINALIZATION_GUIDANCE
from cli_agent.state.sub_runs import START_SUB_RUN, execute_sub_run
from cli_agent.state.evidence_state import EvidenceError
from cli_agent.state.evidence_tools import (
    PLAN_TOOL_NAME, ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME,
    REMOVE_EVIDENCE_TOOL_NAME, EvidenceInputError, EvidenceValidationRejected,
)
from cli_agent.state.evidence_cleanup import note_plan_update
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


async def dispatch_batch(agent, *, message, messages, tool_calls, routes,
                         enabled_server_names, max_tool_calls, phase, knowledge_state,
                         max_concept_reads, state, knowledge_selection_only_mode,
                         transient_rejections):
    """Apply cli-agent's existing product/security rules to one native response.

    The native framework owns the model loop. Batch reservation is kept here
    because the existing public contract forbids partial execution of an
    over-budget batch and requires backend calls before frontend handoff.
    """
    calls = state.tool_calls
    frontend_calls = []
    if phase == "main":
        frontend = getattr(agent, "_agui_frontend_tools", {})
        if frontend:
            from cli_agent.interfaces.ag_ui_frontend_tools import FrontendToolCall, FrontendToolHandoff
            for call in tool_calls:
                function = call.get("function") or {}
                if function.get("name") in frontend and function.get("name") not in {
                    PLAN_TOOL_NAME, ADD_EVIDENCE_TOOL_NAME,
                    UPDATE_EVIDENCE_TOOL_NAME, REMOVE_EVIDENCE_TOOL_NAME, PUBLISH_TOOL_NAME, START_SUB_RUN,
                }:
                    raw_arguments = function.get("arguments")
                    args = parse_tool_arguments(raw_arguments)
                    arguments = (raw_arguments if isinstance(raw_arguments, str)
                                 else json.dumps(args, ensure_ascii=False))
                    frontend_calls.append(
                        FrontendToolCall(
                            id=str(call.get("id") or uuid.uuid4().hex),
                            name=function["name"],
                            arguments=arguments,
                        )
                    )
    backend_calls = (
        [call for call in tool_calls
         if call.get("function", {}).get("name")
         not in (set(getattr(agent, "_agui_frontend_tools", {}))
                 - {PLAN_TOOL_NAME, ADD_EVIDENCE_TOOL_NAME,
                    UPDATE_EVIDENCE_TOOL_NAME, REMOVE_EVIDENCE_TOOL_NAME, PUBLISH_TOOL_NAME, START_SUB_RUN})]
        if frontend_calls else tool_calls
    )
    evidence = getattr(agent, "_evidence_state", None) if phase in {"main", "sub"} else None
    evidence_calls = [
        call for call in backend_calls
        if (call.get("function") or {}).get("name") in {PLAN_TOOL_NAME, ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME, REMOVE_EVIDENCE_TOOL_NAME}
    ] if evidence is not None else []
    backend_calls = [call for call in backend_calls if call not in evidence_calls]
    sub_calls = [call for call in backend_calls if phase == "main" and
                 (call.get("function") or {}).get("name") == START_SUB_RUN]
    backend_calls = [call for call in backend_calls if call not in sub_calls]
    publish_calls = [
        call for call in backend_calls
        if (call.get("function") or {}).get("name") == PUBLISH_TOOL_NAME
    ] if phase == "main" else []
    backend_calls = [call for call in backend_calls if call not in publish_calls]
    # Reserve the full batch BEFORE executing any backend side effects.
    # Frontend calls are just as much part of max_tool_calls as MCP calls.
    if calls + len(frontend_calls) + len(backend_calls) + len(evidence_calls) + len(publish_calls) + len(sub_calls) > max_tool_calls:
        raise RuntimeError(
            f"Abbruch in Phase {phase!r} nach {max_tool_calls} Tool-Aufrufen."
        )
    calls += len(frontend_calls)
    state.tool_calls = calls
    if phase == "knowledge":
        knowledge_stage(agent, "tool_execution")
    calls, knowledge_concept_limit_notice_pending = await process_tool_calls(
        agent,
        assistant_message=message,
        messages=messages,
        tool_calls=backend_calls,
        routes=routes,
        enabled_server_names=enabled_server_names,
        max_tool_calls=max_tool_calls,
        phase=phase,
        knowledge_state=knowledge_state,
        max_concept_reads=max_concept_reads,
        calls=calls,
        knowledge_selection_only_mode=knowledge_selection_only_mode,
        transient_rejections=transient_rejections,
    )
    if phase == "knowledge":
        knowledge_stage(agent, "tool_finished")
    state.tool_calls = calls
    for internal_call in evidence_calls:
        calls += 1
        state.tool_calls = calls
        event_callback = getattr(agent, "event_callback", None)
        event_id = internal_call["id"]
        tool_name = internal_call["function"]["name"]
        if event_callback is not None:
            await event_callback(
                "tool_started",
                {"call_id": event_id, "tool": tool_name},
            )
        status = "success"
        debug_args = (internal_call.get("function") or {}).get("arguments")
        trace_event(agent, "tool.requested", phase=phase, tool=tool_name, call_id=event_id, arguments=debug_args)
        recorder = getattr(agent, "_sdk_tool_argument_recorder", None)
        if recorder is not None:
            recorder(event_id, debug_args)
        debug_error = None
        previous_count = len(evidence.evidences)
        previous_compacted = len(evidence.compacted)
        checked = False
        result_text = None
        try:
            args = parse_tool_arguments(internal_call["function"].get("arguments"))
            if tool_name == PLAN_TOOL_NAME:
                before_plan = copy.deepcopy(evidence.plan)
                plan_result = evidence.update_plan(args)
                if phase == "main":
                    note_plan_update(agent, before_plan, evidence.plan)
                result_text = json.dumps(plan_result, ensure_ascii=False)
            elif tool_name == ADD_EVIDENCE_TOOL_NAME:
                from cli_agent.state.evidence_validation import validate_operation
                checked = await validate_operation(agent, evidence, "add_evidence", args)
                evidence.add_evidence(args)
                if checked:
                    evidence.evidences[args["id"]]["validation_status"] = "supported"
            elif tool_name == REMOVE_EVIDENCE_TOOL_NAME:
                evidence.remove_evidence(args)
            else:
                from cli_agent.state.evidence_validation import validate_operation
                checked = await validate_operation(agent, evidence, "update_evidence", args)
                evidence.update_evidence(args)
                if checked:
                    evidence.evidences[args["id"]]["validation_status"] = "supported"
            if tool_name != PLAN_TOOL_NAME:
                result_text = (
                    "Evidence state successfully updated. "
                    f"Entries: {len(evidence.evidences)} "
                    f"(previously {previous_count}); "
                    f"hidden tool calls: {len(evidence.compacted)} "
                    f"(previously {previous_compacted}). "
                    "Do not save again unless a correction is needed."
                )
            if checked:
                evidence.note_evidence_validation_result(args["id"], None)
                result_text += " Evidence validation: supported."
            logger.info("evidence_state_updated entries=%d hidden=%d",
                        len(evidence.evidences), len(evidence.compacted))
        except asyncio.CancelledError:
            # There is no completed tool result to add to history. Preserve
            # the cancellation even if best-effort diagnostics fail.
            try:
                trace_event(agent, "tool.result", phase=phase, tool=tool_name,
                            call_id=event_id, status="cancelled")
                if evidence.debug_enabled:
                    evidence.record_debug_update(call_id=event_id, arguments=debug_args,
                                                 status="error", error="CancelledError")
                if event_callback is not None:
                    await event_callback("tool_finished", {
                        "call_id": event_id, "tool": tool_name, "status": "error",
                    })
            except (Exception, asyncio.CancelledError):
                logger.warning("evidence_cancellation_diagnostics_failed")
            raise
        except EvidenceValidationRejected as exc:
            status = "error"
            debug_error = f"{type(exc).__name__}: {exc}"
            evidence.note_evidence_validation_result(args["id"], event_id)
            result_text = json.dumps({
                "status": "rejected",
                "validation_status": exc.status,
                "evidence_id": args["id"],
                "reason": exc.reason,
                "retry_instruction": (
                    f"Evidence update NOT applied. To correct this finding, retry {tool_name} "
                    "with exactly the same id (evidence_id) and corrected statement or "
                    "source_refs. Use a new id only for a different finding."
                ),
            }, ensure_ascii=False)
            logger.warning("evidence_update_rejected type=%s", type(exc).__name__)
        except (EvidenceError, EvidenceInputError, TypeError, ValueError, json.JSONDecodeError) as exc:
            status = "error"
            debug_error = f"{type(exc).__name__}: {exc}"
            if tool_name == PLAN_TOOL_NAME:
                result_text = json.dumps({
                    "status": "error", "error": str(exc)[:1800],
                    "plan": evidence.compact_plan(evidence.plan),
                }, ensure_ascii=False)
            else:
                result_text = (
                    "Evidence update NOT applied: " + str(exc)[:1800]
                    + " Correct the specified arguments and retry."
                )
            logger.warning("evidence_update_rejected type=%s", type(exc).__name__)
        trace_event(agent, "tool.result", phase=phase, tool=tool_name, call_id=event_id, result=result_text, status=status)
        if evidence.debug_enabled:
            evidence.record_debug_update(
                call_id=event_id, arguments=debug_args,
                status=status, error=debug_error,
            )
        # Keep a protocol-complete, short confirmation in the model
        # history, but never repeat the potentially huge evidence
        # payload in the assistant tool call's arguments.
        internal_call["function"]["arguments"] = {}
        messages.append({
            "role": "tool",
            "tool_call_id": event_id,
            "content": result_text,
        })
        if event_callback is not None:
            await event_callback(
                "tool_finished",
                {"call_id": event_id, "tool": tool_name,
                 "status": status},
            )
    for sub_call in sub_calls:
        calls += 1
        state.tool_calls = calls
        event_id = sub_call["id"]
        trace_event(agent, "tool.requested", phase=phase, tool=START_SUB_RUN, call_id=event_id, arguments=sub_call["function"].get("arguments"))
        callback = getattr(agent, "event_callback", None)
        if callback is not None:
            await callback("tool_started", {"call_id": event_id, "tool": START_SUB_RUN})
        recorder = getattr(agent, "_sdk_tool_argument_recorder", None)
        if recorder is not None:
            recorder(event_id, sub_call["function"].get("arguments"))
        status = "success"
        try:
            args = parse_tool_arguments(sub_call["function"].get("arguments"))
            result_text = json.dumps(await execute_sub_run(agent, args, coordinator_messages=messages), ensure_ascii=False)
        except (ValueError, RuntimeError, TypeError) as exc:
            status = "error"
            result_text = json.dumps({"status": "failed", "error": str(exc)[:1200]}, ensure_ascii=False)
        trace_event(agent, "tool.result", phase=phase, tool=START_SUB_RUN, call_id=event_id, result=result_text, status=status)
        messages.append({"role": "tool", "tool_call_id": event_id, "content": result_text})
        if callback is not None:
            await callback("tool_finished", {"call_id": event_id, "tool": START_SUB_RUN, "status": status})
    for publish_call in publish_calls:
        calls += 1
        state.tool_calls = calls
        event_id = publish_call["id"]
        trace_event(agent, "tool.requested", phase=phase, tool=PUBLISH_TOOL_NAME, call_id=event_id, arguments=publish_call["function"].get("arguments"))
        event_callback = getattr(agent, "event_callback", None)
        if event_callback is not None:
            await event_callback("tool_started", {"call_id": event_id, "tool": PUBLISH_TOOL_NAME})
        recorder = getattr(agent, "_sdk_tool_argument_recorder", None)
        if recorder is not None:
            recorder(event_id, (publish_call.get("function") or {}).get("arguments"))
        status = "success"
        try:
            args = parse_tool_arguments(publish_call["function"].get("arguments"))
            if set(args) != {"path", "filename"}:
                raise ValueError("path und filename sind erforderlich.")
            artifact_id, published = register_artifact(
                agent._result_artifacts, args["path"], args["filename"],
            )
            # The API session owns the public ID mapping, not the LLM.
            if event_callback is not None:
                await event_callback("artifact_published", {
                    "call_id": event_id, "id": artifact_id, "path": published.path,
                    "filename": published.filename, "mime_type": published.mime_type,
                })
            result_text = "Download published: " + published.filename
        except (ValueError, RuntimeError, OSError) as exc:
            status = "error"
            result_text = "Could not publish download: " + str(exc)[:500]
        trace_event(agent, "tool.result", phase=phase, tool=PUBLISH_TOOL_NAME, call_id=event_id, result=result_text, status=status)
        messages.append({"role": "tool", "tool_call_id": event_id, "content": result_text})
        if event_callback is not None:
            await event_callback("tool_finished", {
                "call_id": event_id, "tool": PUBLISH_TOOL_NAME, "status": status,
            })
    if frontend_calls:
        from cli_agent.interfaces.ag_ui_frontend_tools import FrontendToolHandoff
        # All backend calls from the same model response have been handled
        # locally first. Frontend calls must never enter MCP routing.
        raise FrontendToolHandoff(frontend_calls, message)

    if knowledge_concept_limit_notice_pending and knowledge_state is not None:
        knowledge_selection_only_mode = True
        knowledge_state.retrieval_limited = True
        knowledge_state.limit_reason = ("context_budget" if knowledge_state.chroma_budget_exhausted
                                        else "concept_budget")
        valid_tokens = {
            token: document["path"]
            for token, document in knowledge_state.concepts.items()
        }
        if getattr(knowledge_state, "chroma_budget_exhausted", False):
            notice = (
                "The cumulative Chroma context budget has been reached. "
                "Do not call more tools. Select only relevant, already "
                "registered chunk tokens: "
            )
        else:
            notice = (
                "The configured limit of "
                f"{max_concept_reads} read concepts has been reached. "
                "Do not call more tools. Select only materially useful "
                "agent tokens: "
            )
        messages.append(
            {
                "role": "user",
                "content": (
                    notice
                    + json.dumps(valid_tokens, ensure_ascii=False)
                    + ". Return only the required final JSON object. "
                    + KNOWLEDGE_FINALIZATION_GUIDANCE
                ),
            }
        )
        logger.info(
            "knowledge_concept_limit_reached limit=%d",
            max_concept_reads,
        )
        agent._dump_context(messages, phase=phase)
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
    from cli_agent.native.runtime import ProductPhase

    runner = ProductPhase(
        agent, messages=messages, tools=tools, routes=routes,
        enabled_server_names=enabled_server_names, max_tool_calls=max_tool_calls,
        phase=phase, knowledge_state=knowledge_state,
        max_concept_reads=max_concept_reads, state=run_state or PhaseRunState(),
        reserved_tool_call_ids=reserved_tool_call_ids,
    )
    return await runner.run()

