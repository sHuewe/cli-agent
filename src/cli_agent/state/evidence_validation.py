"""One isolated, tool-free grounding check before committing an evidence."""
from __future__ import annotations

import json
from typing import Any

from cli_agent.state.evidence_tools import EvidenceInputError, EvidenceValidationRejected as EvidenceValidationRejected
from cli_agent.evidence.validation import (
    VALIDATION_SYSTEM_PROMPT as VALIDATION_SYSTEM_PROMPT, MAX_VALIDATION_RETRIES as MAX_VALIDATION_RETRIES,
    build_validation_payload as build_validation_payload,
    MAX_VALIDATION_BYTES as MAX_VALIDATION_BYTES,
    preview_state as preview_state, validate_change, EvidenceValidationOutput as EvidenceValidationOutput,
)

MAX_VALIDATION_DIAGNOSTIC_BYTES = 8 * 1024 * 1024
MAX_VALIDATION_DIAGNOSTIC_RUNS = 64
VALIDATION_PHASE = "evidence_validation"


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


async def validate_record(agent: Any, state: Any, record: dict) -> None:
    """Compatibility entry point; all grounding now runs through the capability."""
    from types import SimpleNamespace
    from cli_agent.evidence.capability import EvidenceCapability
    from cli_agent.native.evidence import EvidenceTransport
    transport = EvidenceTransport(agent)
    capability = EvidenceCapability(
        session=state, registered_sources=True, validation_enabled=True,
        model_runner=transport.run, image_resolver=transport.images,
        skill_knowledge_provider=lambda: getattr(getattr(agent, "_skills", None), "active", {}),
        max_validation_request_bytes=14 * 1024 * 1024,
    )
    await capability._validate(SimpleNamespace(model=None), state, record)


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
