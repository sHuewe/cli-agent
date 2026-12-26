"""One isolated, tool-free grounding check before committing an evidence."""
from __future__ import annotations

from cli_agent.native.isolated_phase import run_isolated_phase

import asyncio
import copy
import json
import logging
import time
import uuid
from typing import Any

from cli_agent.state.evidence_tools import EvidenceInputError, EvidenceValidationRejected
from cli_agent.evidence.validation import (
    VALIDATION_SYSTEM_PROMPT, MAX_VALIDATION_RETRIES, build_validation_payload,
    MAX_VALIDATION_BYTES as MAX_VALIDATION_BYTES,
    preview_state as preview_state, validate_change, EvidenceValidationOutput,
)

LOGGER = logging.getLogger(__name__)
MAX_VALIDATION_DIAGNOSTIC_BYTES = 8 * 1024 * 1024
MAX_VALIDATION_DIAGNOSTIC_RUNS = 64
VALIDATION_PHASE = "evidence_validation"


async def validate_record(agent: Any, state: Any, record: dict) -> None:
    from cli_agent.models.image_input import image_digest, user_message
    images_by_digest = {
        image_digest(part): part
        for message in [*getattr(agent, "history", []), *getattr(agent, "_last_working_messages", [])]
        for part in message.get("images", [])
    }
    from cli_agent.runtime.image_extraction import vision_client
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

    manager = getattr(agent, "_skills", None)
    payload, validation_images, sources, image_guidance = build_validation_payload(
        state, record, skill_knowledge=getattr(manager, "active", {}),
        images_for_source=images_for_source,
    )
    request = [
        {"role": "system", "content": VALIDATION_SYSTEM_PROMPT + image_guidance},
        user_message(payload, validation_images),
    ]
    for attempt in range(1, MAX_VALIDATION_RETRIES + 2):
        diagnostic = {
            "id": "validation-" + uuid.uuid4().hex,
            "evidence_id": record["id"],
            "attempt": attempt,
            "source_refs": [source["source_ref"] for source in sources],
            "parent_phase": "sub" if getattr(agent, "_coordinator_evidence_state", None) is not None else "main",
            "model": getattr(agent.model_client, "model", "unknown"),
            "messages": copy.deepcopy(request),
            "processing_result": {"status": "running"},
        }
        diagnostics = getattr(agent, "_evidence_validation_runs", None)
        if diagnostics is None:
            diagnostics = []
            agent._evidence_validation_runs = diagnostics
        diagnostics.append(diagnostic)
        _bound_diagnostics(diagnostics)
        started = time.monotonic()
        model_event = (getattr(agent, "event_callback", None)
                       if getattr(agent, "_sdk_event_reporting", False) else None)
        call_id = diagnostic["id"]
        result = None
        failure = None
        client = None
        if model_event is not None:
            await model_event("model_started", {"call_id": call_id, "phase": VALIDATION_PHASE})
        try:
            from cli_agent.state.sub_runs import _isolated_sub_run_client
            from cli_agent.models.model import log_model_call_diagnostics
            from cli_agent.platform.telemetry import span, set_attribute
            client = vision_client(agent) if validation_images else _isolated_sub_run_client(agent.model_client)
            diagnostic["model"] = getattr(client, "model", "unknown")
            with span("llm.request", phase=VALIDATION_PHASE,
                      model=getattr(client, "model", "unknown")) as llm_span:
                response = await run_isolated_phase(agent, VALIDATION_PHASE, client=client, messages=request)
                usage = getattr(client, "last_usage", None)
                for field in ("input_tokens", "output_tokens", "total_tokens"):
                    set_attribute(llm_span, "llm." + field, getattr(usage, field, None))
            log_model_call_diagnostics(client, phase=VALIDATION_PHASE)
            raw = response.get("content") if isinstance(response, dict) else None
            if isinstance(raw, str):
                diagnostic["messages"].append({
                    "role": "assistant", "content": raw[:4000],
                })
                if len(raw) > 4000:
                    diagnostic["response_truncated"] = True
            if not isinstance(response, dict) or response.get("tool_calls"):
                raise ValueError("Unexpected validator response.")
            if not isinstance(raw, str) or len(raw) > 4000:
                raise ValueError("Invalid validator output size.")
            from cli_agent.runtime.agent_conversation import _normalize_json_response
            normalized, error = _normalize_json_response(raw)
            if error is not None:
                raise ValueError("Invalid validator JSON.")
            result = EvidenceValidationOutput.model_validate_json(normalized).model_dump()
        except asyncio.CancelledError:
            diagnostic["processing_result"] = {"status": "cancelled"}
            raise
        except Exception as exc:
            failure = exc
            diagnostic["processing_result"] = {
                "status": "technical_error", "error_type": type(exc).__name__,
                "will_retry": attempt <= MAX_VALIDATION_RETRIES,
            }
            LOGGER.warning("evidence_validation_failed type=%s attempt=%d retry=%s",
                           type(exc).__name__, attempt, attempt <= MAX_VALIDATION_RETRIES)
        else:
            diagnostic["processing_result"] = dict(result)
            LOGGER.info("evidence_validation status=%s attempt=%d", result["status"], attempt)
        finally:
            diagnostic["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
            usage = getattr(client, "last_usage", None)
            diagnostic["usage"] = {
                field: getattr(usage, field, None)
                for field in ("input_tokens", "output_tokens", "total_tokens")
            }
            _bound_diagnostics(diagnostics)
            LOGGER.info("evidence_validation_attempt attempt=%d duration_ms=%s status=%s",
                        attempt, diagnostic["duration_ms"], diagnostic["processing_result"]["status"])
            if model_event is not None:
                await model_event("model_finished", {
                    "call_id": call_id, "phase": VALIDATION_PHASE,
                    "status": "success" if diagnostic["processing_result"]["status"] in
                    ("supported", "contradicted", "insufficient_sources") else "error",
                })
            from cli_agent.runtime.debug_trace import trace_event
            trace_event(agent, "diagnostic.snapshot", name="evidence_validation_runs.json", value=diagnostics)
        if failure is not None:
            if attempt <= MAX_VALIDATION_RETRIES:
                continue
            raise EvidenceInputError(
                "Evidence validation unavailable; proposal not saved. "
                "Technical retry exhausted; do not rewrite the claim solely because of this error."
            ) from failure
        if result["status"] != "supported":
            raise EvidenceValidationRejected(result["status"], result["reason"])
        return


def _bound_diagnostics(records: list[dict]) -> None:
    """Keep recent exact requests only; never put diagnostics into model history."""
    if len(records) > MAX_VALIDATION_DIAGNOSTIC_RUNS:
        del records[:-MAX_VALIDATION_DIAGNOSTIC_RUNS]
    sizes = [len(json.dumps(record, ensure_ascii=False).encode("utf-8")) for record in records]
    total = sum(sizes)
    while len(records) > 1 and total > MAX_VALIDATION_DIAGNOSTIC_BYTES:
        total -= sizes.pop(0)
        records.pop(0)


async def validate_operation(agent: Any, state: Any, operation: str, args: dict) -> bool:
    if not getattr(agent, "_evidence_validation_enabled", False):
        return False

    async def validator(source_state, record):
        await validate_record(agent, source_state, record)

    return await validate_change(state, operation, args, validator)
