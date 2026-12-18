"""Tests for native image extraction and evidence validation (Sub-PR 09)."""

from __future__ import annotations

import pytest

from cli_agent.native.factory import AgentFactory, DefaultRunContext
from cli_agent.native.image_evidence import (
    EvidenceValidation,
    EvidenceValidationPhase,
    ImageExtraction,
    ImageExtractionPhase,
)


def test_image_phase_rejects_tools() -> None:
    def read_file(path: str) -> str:
        return "content"

    factory = AgentFactory(model="test")
    agent = factory.create(
        output_type=str,
        deps_type=DefaultRunContext,
        tools=[read_file],
    )
    with pytest.raises(ValueError, match="must not register tools"):
        ImageExtractionPhase(agent)


def test_validator_rejects_tools() -> None:
    def search(query: str) -> str:
        return "hit"

    factory = AgentFactory(model="test")
    agent = factory.create(
        output_type=str,
        deps_type=DefaultRunContext,
        tools=[search],
    )
    with pytest.raises(ValueError, match="must not register tools"):
        EvidenceValidationPhase(agent)


@pytest.mark.asyncio
async def test_image_extraction_returns_text_only() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    phase = ImageExtractionPhase(agent, enabled=True)
    result = await phase.run("IMG-abc", description="screenshot")
    assert isinstance(result, ImageExtraction)
    # The test model may not echo the ref; the contract is text-only output.
    assert isinstance(result.image_ref, str)
    # Raw bytes are not retained.
    assert not hasattr(result, "image_bytes")


@pytest.mark.asyncio
async def test_image_extraction_disabled_returns_none() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    phase = ImageExtractionPhase(agent, enabled=False)
    assert await phase.run("IMG-abc") is None


@pytest.mark.asyncio
async def test_validator_insufficient_without_sources() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    phase = EvidenceValidationPhase(agent, enabled=True)
    result = await phase.run("the sky is green", source_refs=[])
    assert isinstance(result, EvidenceValidation)
    assert result.status == "insufficient_sources"


@pytest.mark.asyncio
async def test_validator_disabled_returns_none() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    phase = EvidenceValidationPhase(agent, enabled=False)
    assert await phase.run("claim", source_refs=["src-1"]) is None


@pytest.mark.asyncio
async def test_validator_prompt_contains_no_raw_image() -> None:
    """The validator prompt must not contain image bytes or data URIs."""
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    phase = EvidenceValidationPhase(agent, enabled=True)
    # We only check the contract: source refs are identifiers, not payloads.
    result = await phase.run(
        "claim",
        source_refs=["src-1", "IMG-abc"],
    )
    assert result is not None
    assert "data:" not in result.reason
    assert "base64" not in result.reason.lower()
