"""Native image extraction and evidence validation phases.

This module connects native multimodal inputs, structured extraction and
validator runs, typed evidences and existing source references. The image
extraction and evidence validation phases remain separate and configurable.
The validator has no tool access. Raw images are not re-transmitted after
extraction. No custom JSON-parsing or retry engine is introduced; native
structured output is used.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from cli_agent.native.main_agent import NativeMainAgent


class ImageExtraction(BaseModel):
    """Structured result of one image extraction run.

    Contains only the textual extraction. Raw image bytes are not retained
    in the result so they cannot be re-transmitted to later phases.
    """

    image_ref: str
    observations: str
    uncertainty: str = ""

    model_config = {"extra": "forbid"}


class EvidenceValidation(BaseModel):
    """Typed evidence grounding result.

    Matches the existing validator contract: supported, contradicted or
    insufficient_sources. The validator receives only source snapshots and
    the claim; it has no tool access.
    """

    status: Literal["supported", "contradicted", "insufficient_sources"]
    reason: str
    source_refs: list[str] = Field(default_factory=list)

    model_config = {"extra": "forbid"}


class ImageExtractionPhase:
    """Configurable image extraction phase with no tool access.

    The phase accepts a native agent that must not register tools. It
    returns a structured extraction and does not retain raw image bytes.
    """

    def __init__(
        self,
        agent: Agent[Any, Any],
        *,
        enabled: bool = True,
        session_id: str = "image_extraction",
    ) -> None:
        tool_names = _agent_tool_names(agent)
        if tool_names:
            raise ValueError(
                f"Image extraction phase must not register tools: {sorted(tool_names)}"
            )
        self._session = NativeMainAgent(agent, session_id=session_id)
        self.enabled = enabled

    async def run(
        self,
        image_ref: str,
        *,
        description: str = "",
    ) -> ImageExtraction | None:
        """Extract textual information for one image reference.

        Returns ``None`` when the phase is disabled. The result contains
        only text; the raw image is not stored.
        """
        if not self.enabled:
            return None
        prompt = (
            f"Extract factual observations for image {image_ref}. "
            f"Context: {description or 'none'}."
        )
        result = await self._session.run(prompt, output_type=ImageExtraction)
        extraction = getattr(result, "output", None)
        if isinstance(extraction, ImageExtraction):
            return extraction
        return ImageExtraction(
            image_ref=image_ref,
            observations=str(result),
            uncertainty="native extraction fallback",
        )


class EvidenceValidationPhase:
    """Tool-free evidence validation phase.

    The validator agent must not register tools. It receives only the claim
    and the list of source references; raw images are never included.
    """

    def __init__(
        self,
        agent: Agent[Any, Any],
        *,
        enabled: bool = True,
        session_id: str = "evidence_validation",
    ) -> None:
        tool_names = _agent_tool_names(agent)
        if tool_names:
            raise ValueError(
                f"Evidence validation phase must not register tools: {sorted(tool_names)}"
            )
        self._session = NativeMainAgent(agent, session_id=session_id)
        self.enabled = enabled

    async def run(
        self,
        claim: str,
        *,
        source_refs: list[str],
    ) -> EvidenceValidation | None:
        """Validate a claim against the supplied source references.

        Returns ``None`` when the phase is disabled. The prompt contains
        only the claim and source identifiers, never raw image bytes.
        """
        if not self.enabled:
            return None
        if not source_refs:
            return EvidenceValidation(
                status="insufficient_sources",
                reason="No source references supplied.",
                source_refs=[],
            )
        prompt = (
            f"Claim: {claim}\n"
            f"Source references: {', '.join(source_refs)}\n"
            "Return a grounding status. Do not use tools."
        )
        result = await self._session.run(prompt, output_type=EvidenceValidation)
        validation = getattr(result, "output", None)
        if isinstance(validation, EvidenceValidation):
            return validation
        return EvidenceValidation(
            status="insufficient_sources",
            reason="native validation fallback",
            source_refs=list(source_refs),
        )


def _agent_tool_names(agent: Agent[Any, Any]) -> set[str]:
    """Extract tool names from function tools and constructor toolsets."""
    names: set[str] = set()
    function_toolset = getattr(agent, "_function_toolset", None)
    if function_toolset is not None:
        tools = getattr(function_toolset, "tools", {})
        if isinstance(tools, dict):
            names.update(tools.keys())
    for toolset in getattr(agent, "toolsets", ()) or ():
        raw = getattr(toolset, "tools", None)
        if isinstance(raw, dict):
            names.update(raw.keys())
        elif isinstance(raw, (list, tuple, set)):
            names.update(str(n) for n in raw)
    return names
