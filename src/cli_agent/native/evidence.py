"""Product boundary for the native evidence capability.

Only transport, authorized source snapshots, trace events and tool admission
belong here. The capability owns the tools, evidence operations, validation
retry/gate, cleanup delta and model-history projection.
"""
from __future__ import annotations

import asyncio
import copy
import json
import time
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import get_args

from pydantic import ValidationError

from pydantic_ai import ModelRetry
from pydantic_ai.capabilities import AbstractCapability

from cli_agent.evidence.capability import (
    EvidenceCapability, EVIDENCE_TOOL_NAMES, ADD_EVIDENCE_TOOL_NAME,
    UPDATE_EVIDENCE_TOOL_NAME, REMOVE_EVIDENCE_TOOL_NAME, GET_SOURCE_TOOL_NAME, EvidenceType,
)
from cli_agent.evidence.core import EvidenceInputError
from cli_agent.security.tool_arguments import parse_tool_arguments
from cli_agent.models.image_input import user_message
from cli_agent.native.isolated_phase import run_isolated_phase
from cli_agent.native.provider import native_messages, product_messages
from cli_agent.runtime.context_diagnostics import checkpoint_context
from cli_agent.runtime.debug_trace import trace_event
from cli_agent.state.evidence_diagnostics import conversation_history_for_cleanup, MAX_CLEANUP_DIAGNOSTIC_RUNS
from cli_agent.native.tool_results import take_trusted_tool_result


MAX_VALIDATION_DIAGNOSTIC_BYTES = 8 * 1024 * 1024
MAX_VALIDATION_DIAGNOSTIC_RUNS = 64


# Only host-owned field names and fixed schema hints may be copied into
# canonical tool results. Raw validation messages, inputs and unknown field
# names can contain arbitrary model-supplied content.
_EVIDENCE_CHANGE_HINTS = {
    "id": "Supply an evidence ID as a string.",
    "type": "Allowed types: " + ", ".join(get_args(EvidenceType)) + ".",
    "statement": "Supply the statement as a string.",
    "source_refs": "Supply a list of source reference strings, using existing S/C/E references.",
}
_EVIDENCE_ARGUMENT_HINTS = {
    ADD_EVIDENCE_TOOL_NAME: _EVIDENCE_CHANGE_HINTS,
    UPDATE_EVIDENCE_TOOL_NAME: {
        **_EVIDENCE_CHANGE_HINTS, "remove": "Supply a boolean for remove.",
    },
    REMOVE_EVIDENCE_TOOL_NAME: {"evidence_ids": "Supply a list of evidence ID strings."},
    GET_SOURCE_TOOL_NAME: {
        "source_ref": "Supply a source reference string from compacted_sources.",
        "offset": "Supply an integer offset.",
    },
}


def _evidence_argument_error(tool_name, error):
    """Report bounded, actionable schema errors without reflecting raw input."""
    hints = _EVIDENCE_ARGUMENT_HINTS.get(tool_name, {})
    details = []
    if isinstance(error, ValidationError):
        for item in error.errors(include_url=False, include_context=False, include_input=False):
            loc = item["loc"]
            field = loc[0] if loc else None
            if item["type"] in {"extra_forbidden", "unexpected_keyword_argument"}:
                detail = "Use only parameters declared in the tool schema."
            elif field in hints:
                prefix = "Missing required field" if item["type"] == "missing" else "Invalid field"
                detail = f"{prefix} '{field}'. {hints[field]}"
            else:
                continue
            if detail not in details:
                details.append(detail)
            # Errors can contain arbitrarily many invalid list entries.
            if len(details) >= 5:
                break
    if not details:
        details.append("Supply a JSON object matching the tool schema.")
    return {
        "status": "error",
        "reason": "Invalid evidence tool arguments. " + " ".join(details),
        "message": "Tool call NOT executed. Correct the arguments and retry.",
    }


def product_image_resolver(agent):
    from cli_agent.models.image_input import image_digest
    images_by_digest = {
        image_digest(part): part
        for message in [*getattr(agent, "history", []), *getattr(agent, "_last_working_messages", [])]
        for part in message.get("images", [])
    }
    archived = getattr(getattr(agent, "_image_context", None), "images", {})
    images_by_digest.update({image_digest(part): part for part in archived.values()})
    def images_for_source(source, content, ref):
        source_type = source.get("tool_name")
        images = []
        if source_type in {"user_message", "image_extraction", "agent__request_image_extraction"}:
            try:
                source_value = json.loads(content)
            except ValueError:
                source_value = None
            if source_type == "agent__request_image_extraction" and isinstance(source_value, dict):
                source_value = source_value.get("extraction")
            if isinstance(source_value, dict):
                image_keys = source_value.get("image_digests", []) if source_type == "user_message" else source_value.get("image_refs", [])
                originals = images_by_digest if source_type == "user_message" else archived
                for key in image_keys:
                    if key not in originals or not getattr(agent, "vision_enabled", True):
                        raise EvidenceInputError(f"insufficient_sources: image unavailable for {ref}.")
                    part = originals[key]
                    images.append(part)
        return images

    return images_for_source


def _bound_diagnostics(records: list[dict]) -> None:
    """Keep recent exact requests only; never put diagnostics into model history."""
    if len(records) > MAX_VALIDATION_DIAGNOSTIC_RUNS:
        del records[:-MAX_VALIDATION_DIAGNOSTIC_RUNS]
    sizes = [len(json.dumps(record, ensure_ascii=False).encode("utf-8")) for record in records]
    total = sum(sizes)
    while len(records) > 1 and total > MAX_VALIDATION_DIAGNOSTIC_BYTES:
        total -= sizes.pop(0)
        records.pop(0)


class EvidenceTransport:
    """One tool-free guarded request per capability inference attempt."""

    def __init__(self, owner):
        self.owner = owner
        self.cleanup_record = None

    def images(self, source, content, ref):
        originals = product_image_resolver(self.owner)(source, content, ref)
        if not originals:
            return []
        return list(native_messages([user_message("", originals)])[0].parts[0].content[1:])

    async def run(self, *, phase, model, instructions, payload, images, output_type,
                  record=None, attempt=1, retry_available=True):
        from cli_agent.runtime.agent_conversation import _normalize_json_response
        from cli_agent.runtime.image_extraction import vision_client
        from cli_agent.models.model import isolated_model_client
        from cli_agent.models.model import log_model_call_diagnostics
        owner = self.owner
        request = [{"role": "system", "content": instructions}, user_message(payload)]
        if images:
            from pydantic_ai.messages import ModelRequest, UserPromptPart
            request[1] = product_messages([ModelRequest(parts=[UserPromptPart([payload, *images])])])[0]
        client = vision_client(owner) if images else isolated_model_client(owner.model_client)
        validation = phase == "evidence_validation"
        call_id = f"{'validation' if validation else 'cleanup'}-{uuid.uuid4().hex}"
        diagnostic = {
            "id": call_id, "messages": copy.deepcopy(request),
            "model": getattr(client, "model", "unknown"),
            "processing_result": {"status": "running"},
        }
        if validation:
            diagnostic.update(evidence_id=record["id"], attempt=attempt,
                              source_refs=[s.get("source_ref", s["call_id"]) for s in record["tool_calls"]],
                              parent_phase="sub" if getattr(owner, "_coordinator_evidence_state", None) is not None else "main")
            diagnostics = getattr(owner, "_evidence_validation_runs", None)
            if diagnostics is None:
                diagnostics = owner._evidence_validation_runs = []
            diagnostics.append(diagnostic)
            _bound_diagnostics(diagnostics)
        else:
            diagnostics = getattr(owner, "_cleanup_runs", None)
            if diagnostics is None:
                diagnostics = owner._cleanup_runs = []
            diagnostics.append(diagnostic)
            del diagnostics[:-MAX_CLEANUP_DIAGNOSTIC_RUNS]
            self.cleanup_record = diagnostic
            count = len(owner._evidence_state.evidences)
            diagnostic["processing_result"].update(evidences_before=count, evidences_after=count)
        callback = getattr(owner, "event_callback", None) if getattr(owner, "_sdk_event_reporting", False) else None
        started = time.monotonic()
        status = "error"
        checkpoint_context(owner, f"{phase}.started")
        if callback is not None:
            await callback("model_started", {"call_id": call_id, "phase": phase})
        try:
            from cli_agent.platform.telemetry import span, set_attribute
            with span("llm.request", phase=phase, model=getattr(client, "model", "unknown")) as llm_span:
                response = await run_isolated_phase(owner, phase, client=client, messages=request)
                usage = getattr(client, "last_usage", None)
                for field in ("input_tokens", "output_tokens", "total_tokens"):
                    set_attribute(llm_span, "llm." + field, getattr(usage, field, None))
            log_model_call_diagnostics(client, phase=phase)
            raw = response.get("content")
            max_chars = 4000 if validation else 32000
            if isinstance(raw, str):
                diagnostic["messages"].append({"role": "assistant", "content": raw[:max_chars]})
            if not isinstance(raw, str) or len(raw) > max_chars or response.get("tool_calls"):
                raise ValueError("Invalid isolated evidence response.")
            normalized, error = _normalize_json_response(raw)
            if error is not None:
                raise ValueError("Invalid evidence JSON.")
            output = output_type.model_validate_json(normalized)
            if validation:
                diagnostic["processing_result"] = output.model_dump(exclude_none=True)
            status = "success"
            return output
        except asyncio.CancelledError:
            diagnostic["processing_result"]["status"] = "cancelled"
            raise
        except Exception as exc:
            diagnostic["processing_result"].update(status="technical_error", error_type=type(exc).__name__)
            if validation:
                diagnostic["processing_result"]["will_retry"] = retry_available
            raise
        finally:
            diagnostic["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
            usage = getattr(client, "last_usage", None)
            diagnostic["usage"] = {name: getattr(usage, name, None) for name in
                                   ("input_tokens", "output_tokens", "total_tokens")}
            if validation:
                _bound_diagnostics(diagnostics)
            if callback is not None:
                await callback("model_finished", {"call_id": call_id, "phase": phase, "status": status})
            trace_event(owner, "diagnostic.snapshot", name="evidence_validation_runs.json" if validation else "cleanup_runs.json", value=diagnostics)
            checkpoint_context(owner, f"{phase}.finished")

    def cleanup_finished(self, status):
        if self.cleanup_record is not None:
            self.cleanup_record["processing_result"].update(status=status, evidences_after=len(self.owner._evidence_state.evidences))
            trace_event(self.owner, "diagnostic.snapshot", name="cleanup_runs.json", value=self.owner._cleanup_runs)
            self.cleanup_record = None
            checkpoint_context(self.owner, "cleanup.applied")


class EvidenceProductBridge(AbstractCapability):
    """Provide trusted canonical history and observe admitted native tool calls."""

    def __init__(self, phase, *, override=False, deps=None):
        self.phase = phase
        self.override = override
        self.deps = deps

    async def before_model_request(self, ctx, request_context):
        if self.override:
            return request_context
        # Before canonical history and the evidence projection are rebuilt,
        # when all previous model/tool/validation/sub-run effects have settled.
        await self.phase.prepare_model_input()
        messages = native_messages(self.phase.messages, trusted_tool_results=True,
                                   evidence_state=self.phase.agent._evidence_state)
        return replace(request_context, messages=messages)

    async def after_model_request(self, ctx, *, request_context, response):
        if self.override:
            # SDK replacement agents split native and external tool batches.
            # Remember the original response before either category executes.
            mutations = {ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME, REMOVE_EVIDENCE_TOOL_NAME}
            from pydantic_ai.messages import ToolCallPart
            self.phase.allow_plan_completion = not any(
                isinstance(part, ToolCallPart) and part.tool_name in mutations
                for part in response.parts
            )
        return response

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        if tool_def.name not in EVIDENCE_TOOL_NAMES:
            return await handler(args)
        phase = self.phase
        name, call_id = call.tool_name, call.tool_call_id
        if self.override:
            # SDK agents have their own provider and native tool graph, but
            # product flow restrictions and call identity remain authoritative.
            offered = phase.get_tools()
            prior = {m.get("tool_call_id") for m in phase.messages}
            if name not in {t["function"]["name"] for t in offered} or call_id in prior:
                raise ModelRetry("Evidence tool is not authorized in this phase.")
            message = {"role": "assistant", "content": "", "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": name, "arguments": copy.deepcopy(call.args)}}]}
            phase.admit_response(message, {t["function"]["name"] for t in offered})
            if message["tool_calls"][0]["id"] != call_id:
                raise ModelRetry("Evidence tool call ID was reused.")
        if not any(c["id"] == call_id and c["function"]["name"] == name for c in phase.accepted):
            raise ModelRetry("Evidence tool is not authorized in this phase.")
        if call_id in phase.results:
            raise ModelRetry("Evidence tool call was already resolved.")
        return await record_evidence_tool(phase, call_id, name, lambda: handler(args), deps=self.deps)

    async def on_tool_validate_error(self, ctx, *, call, tool_def, args, error):
        phase = self.phase
        if not self.override and tool_def.name in EVIDENCE_TOOL_NAMES and any(
            c["id"] == call.tool_call_id and c["function"]["name"] == call.tool_name for c in phase.accepted
        ) and call.tool_call_id not in phase.results:
            async def invalid():
                return _evidence_argument_error(tool_def.name, error)
            await record_evidence_tool(phase, call.tool_call_id, call.tool_name, invalid)
        raise error


def _retainable_failed_evidence_args(raw_args):
    try:
        # The valid evidence schema has bounded statements, IDs and source
        # lists. Keep normal failures, but cap the serialized replay size.
        if isinstance(raw_args, str) and len(raw_args.encode("utf-8")) > 8192:
            return False
        args = parse_tool_arguments(raw_args)
        return len(json.dumps(args, ensure_ascii=False, allow_nan=False).encode("utf-8")) <= 8192
    except (ValueError, TypeError, RecursionError):
        return False


async def record_evidence_tool(phase, call_id, name, operation, *, deps=None):
    owner = phase.agent
    callback = getattr(owner, "event_callback", None)
    raw_args = next(c["function"]["arguments"] for c in phase.accepted if c["id"] == call_id)
    trace_event(owner, "tool.requested", phase=phase.phase, tool=name, call_id=call_id, arguments=raw_args)
    recorder = getattr(owner, "_sdk_tool_argument_recorder", None)
    if recorder is not None:
        recorder(call_id, raw_args)
    if callback is not None:
        await callback("tool_started", {"call_id": call_id, "tool": name})
    status = "error"
    result = None
    try:
        result = await operation()
        status = "success" if result.get("status") == "success" else "error"
        if status == "success" and name != GET_SOURCE_TOOL_NAME:
            # Make the committed E versions available even to a debug export
            # taken before the next model request.
            owner._evidence_state.sync_evidence_sources()
        content = json.dumps(result, ensure_ascii=False)
        phase.results[call_id] = content
        phase.messages.append({"role": "tool", "tool_call_id": call_id, "content": content})
        # Preserve bounded evidence proposals (including successful calls) so
        # the model can follow the source-to-finding sequence. Never retain
        # arbitrary malformed/oversized payloads in the working transcript.
        matching = next(c for c in phase.pending["tool_calls"] if c["id"] == call_id)
        if not _retainable_failed_evidence_args(raw_args):
            matching["function"]["arguments"] = {}
        phase.state.tool_calls += 1
        if deps is not None and phase.phase == "sub":
            deps.new_evidence_ids.update(phase.native_tokens())
        return result
    except asyncio.CancelledError:
        status = "cancelled"
        try:
            trace_event(owner, "tool.result", phase=phase.phase, tool=name, call_id=call_id, status=status)
            if callback is not None:
                await callback("tool_finished", {"call_id": call_id, "tool": name, "status": "error"})
        except (Exception, asyncio.CancelledError):
            # Diagnostics must not mask cancellation.
            import logging
            logging.getLogger(__name__).warning("evidence_cancellation_diagnostics_failed")
        raise
    finally:
        if status != "cancelled":
            trace_event(owner, "tool.result", phase=phase.phase, tool=name, call_id=call_id,
                        result=json.dumps(result, ensure_ascii=False) if result is not None else None, status=status)
            if callback is not None:
                await callback("tool_finished", {"call_id": call_id, "tool": name, "status": status})


async def invoke_hosted_evidence(phase, call):
    """The exported SDK graph is outside the exclusive product worker lease."""
    name = call["function"]["name"]
    ctx = SimpleNamespace(model=None, run_id="session-phase", tool_call_id=call["id"])
    async def invoke():
        try:
            args = parse_tool_arguments(call["function"]["arguments"])
            return await phase.hosted_evidence.invoke_registered_tool(ctx, name, args)
        except (ValueError, EvidenceInputError):
            return {"status": "error", "reason": "Invalid or disabled evidence tool arguments."}
    return await record_evidence_tool(phase, call["id"], name, invoke)


def evidence_capabilities(phase, *, override=False, deps=None):
    state = getattr(phase.agent, "_evidence_state", None)
    if state is None or phase.phase not in {"main", "sub"}:
        return []
    transport = EvidenceTransport(phase.agent)
    owner = phase.agent
    return [
        EvidenceProductBridge(phase, override=override, deps=deps),
        EvidenceCapability(
            session=state, registered_sources=True, product_state_message=not override,
            trusted_tool_result=lambda part: take_trusted_tool_result(state, part),
            validation_enabled=getattr(owner, "_evidence_validation_enabled", False),
            cleanup_enabled=phase.phase == "main",
            tool_filter=lambda ctx, name: name in {t["function"]["name"] for t in phase.get_tools()},
            image_resolver=transport.images, model_runner=transport.run,
            max_validation_request_bytes=14 * 1024 * 1024,
            skill_knowledge_provider=lambda: getattr(getattr(owner, "_skills", None), "active", {}),
            conversation_provider=lambda: conversation_history_for_cleanup(
                getattr(owner, "history", []), getattr(owner, "_cleanup_question", "")),
            cleanup_observer=transport.cleanup_finished,
            readonly_evidence_ids=frozenset(getattr(state, "_sub_run_inherited_ids", ())),
        ),
    ]
