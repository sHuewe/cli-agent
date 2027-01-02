"""Managed phase outputs are data contracts, never authorized effects."""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, replace

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.output import OutputObjectDefinition
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryFeedbackPart, RetryPromptPart, SystemPromptPart, TextPart, ToolCallPart, ToolReturnPart

from cli_agent.runtime.product_phase import _assign_tool_call_ids

OUTPUT_NAME = "final_result"
STRUCTURED_PHASES = frozenset({"planning", "knowledge", "sub"})


def supports_native_output(client):
    return callable(getattr(client, "request_native", None)) and getattr(client, "supports_native_requests", True)


@dataclass(frozen=True)
class TextPhaseOutput:
    """Host-owned schema and transport for a managed structured text output."""
    mode: str
    object: OutputObjectDefinition


def output_instructions(messages, output_tools=(), text_output: TextPhaseOutput | None = None):
    """Describe the transport without changing phase-specific output semantics."""
    if text_output is not None:
        # Keep the actual schema in the host-projected transcript (also for
        # NativeOutput, where the provider receives it as a response format).
        instruction = (
            "After all required tool work has returned, provide exactly one final JSON object "
            "as assistant text matching this schema. Do not call a tool or include "
            "Markdown, explanations or questions outside the JSON. "
            "This output does not execute actions, grant permissions or create sources.\n"
            + json.dumps(text_output.object.json_schema, ensure_ascii=False, separators=(",", ":"))
        )
    elif output_tools:
        instruction = (
            "Return the required final JSON object as arguments to the final_result output tool, "
            "not as assistant text. Call final_result alone, after all execution tools have returned. "
            "This output does not execute actions, grant permissions or create sources."
        )
    else:
        return messages
    for index, message in enumerate(messages):
        if isinstance(message, ModelRequest):
            for part_index, part in enumerate(message.parts):
                if isinstance(part, SystemPromptPart):
                    parts = list(message.parts)
                    parts[part_index] = replace(part, content=part.content + "\n\n" + instruction)
                    return [*messages[:index], replace(message, parts=parts), *messages[index + 1:]]
    return [ModelRequest(parts=[SystemPromptPart(instruction)]), *messages]


def _output_error(call_id, feedback):
    # Synthetic validation feedback is never a successful backend result.
    return {"role": "tool", "tool_call_id": call_id, "content": feedback,
            "_meta": {"native_tool_outcome": "failed"}}


def route_output(phase, response, message, output_tools, text_output=None):
    """Keep the output processor outside the effect admission/dispatch path.

    A mixed response cannot finish the run: only its effect calls proceed
    through the existing policy. A sole output call keeps its original raw
    arguments for Pydantic AI's validation, never the inert effect placeholder.
    """
    if not output_tools:
        # The graph validates the admitted text. If it requests a retry,
        # project its feedback into the authoritative transcript as well.
        if text_output is not None and not message.get("tool_calls"):
            phase._output_feedback = (None, None)
        return None
    names = {t.name for t in output_tools}
    calls = message.get("tool_calls", [])
    outputs = [c for c in calls if c["function"]["name"] in names]
    effects = [c for c in calls if c["function"]["name"] not in names]
    if effects:
        if outputs:
            message["tool_calls"] = effects
        return None
    if not outputs:
        phase._output_feedback = (None, None)
        return None
    evidence = getattr(phase.agent, "_evidence_state", None)
    reserved = set(getattr(phase, "reserved_tool_call_ids", ())) | set(getattr(evidence, "tool_results", {}))
    _assign_tool_call_ids(message, phase.messages, reserved_ids=reserved)
    phase.messages.append(message)
    if len(outputs) > 1:
        # None of the ambiguous candidates may reach output validation or
        # effect admission. Close each raw call in the canonical transcript
        # with failed feedback, then let the native structured-output graph
        # reject a text response and spend its existing output retry budget.
        feedback = "Multiple final_result calls were rejected. Return exactly one final_result call."
        phase.messages.extend(_output_error(call["id"], feedback) for call in outputs)
        phase._output_feedback = (None, None)
        return ModelResponse(parts=[TextPart(feedback)], model_name=response.model_name,
                             usage=response.usage)
    call = outputs[0]
    phase._output_feedback = (call["function"]["name"], call["id"])
    return ModelResponse(parts=[ToolCallPart(call["function"]["name"],
                                           copy.deepcopy(call["function"]["arguments"]), call["id"])],
                         model_name=response.model_name, usage=response.usage)


class PhaseOutputFeedback(AbstractCapability):
    """Copy only native output retry feedback into the authoritative transcript.

    The Evidence bridge subsequently rebuilds its projection from this history.
    Retry feedback is synthetic, never a trusted backend result or a source.
    """

    def __init__(self, phase, *, mode="tool"):
        self.phase = phase
        self.mode = mode

    async def before_model_request(self, ctx, request_context):
        pending = getattr(self.phase, "_output_feedback", None)
        if pending is None:
            return request_context
        self.phase._output_feedback = None
        name, call_id = pending
        if self.mode != "tool":
            feedback = (
                "Return exactly one JSON object as assistant text satisfying the phase contract "
                "and authorized references. No tool call, Markdown or commentary in the final answer."
            )
            if self.phase.phase == "planning":
                feedback += " Return plan:null or a plan with goal and step descriptions only; no further tools."
            elif self.phase.phase == "sub":
                feedback += (
                    " Use existing results; do not repeat completed work. Save substantiated new findings "
                    "first if needed and offered. Allowed status values: completed/partial/blocked/failed. "
                    "Return only newly saved finding IDs; incomplete work must not be reported as completed."
                )
        else:
            feedback = "Return a single final_result call satisfying the phase contract and authorized references."
        if self.mode == "tool" and self.phase.phase == "planning":
            feedback = (
                "Return a single final_result call satisfying the phase contract. "
                "Call the actual tool now, with its plan argument only. "
                "Do not print JSON, Markdown, explanations or questions as assistant text."
            )
        elif self.mode == "tool" and self.phase.phase == "sub":
            feedback = (
                "Use existing results; do not repeat completed work. If needed and offered, "
                "save substantiated new findings using agent__add_evidence first. "
                + feedback
                + " Call the actual final_result tool alone, not JSON, Markdown or assistant text. "
                "Pass status (completed/partial/blocked/failed), summary, evidence_ids "
                "(only newly saved finding IDs), confidence (high/medium/low), and uncertainties. "
                "Do not use status=success. Use completed only when the assigned work is complete "
                "and substantiated; use partial for incomplete work with findings. "
                "Do not report unverified results."
            )
        last = request_context.messages[-1] if request_context.messages else None
        if isinstance(last, ModelRequest):
            for part in last.parts:
                # Pydantic AI 2.82 represents output-tool validation failures
                # as retried output returns. Only copy the matching graph part.
                if (isinstance(part, ToolReturnPart) and name is not None
                        and part.tool_name == name and part.tool_call_id == call_id
                        and part.tool_kind == "output" and part.outcome == "retried"):
                    feedback = part.model_response_str(wrap_if_error=False)[:1600] + "\n" + feedback
                    break
                if self.mode != "tool" and name is None and isinstance(part, RetryFeedbackPart):
                    # Text output retries in Pydantic AI 2.82 use this part.
                    # Our output validators supply bounded host-owned reasons;
                    # never echo rejected raw JSON or arbitrary validation inputs.
                    if part.retry.cause == "model_retry" and isinstance(part.content, str):
                        feedback = part.content[:1600] + "\n" + feedback
                    elif part.retry.cause == "validation_error":
                        feedback = "Output failed JSON schema validation. Check required fields and types.\n" + feedback
                    break
                if isinstance(part, RetryPromptPart) and part.tool_name == name and (
                    name is None or part.tool_call_id == call_id
                ):
                    feedback = part.model_response()[:1600] + "\n" + feedback
                    break
        if name is None:
            self.phase.messages.append({"role": "user", "content": feedback})
        else:
            self.phase.messages.append(_output_error(call_id, feedback))
        if self.phase.phase == "planning":
            # Preserve the preparation phase's output-only repair policy.
            self.phase.output_only = True
        return request_context
