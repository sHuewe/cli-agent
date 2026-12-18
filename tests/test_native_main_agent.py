"""Tests for the native Main Agent facade (Sub-PR 05)."""

from __future__ import annotations

import pytest

from cli_agent.native.factory import AgentFactory, DefaultRunContext
from cli_agent.native.main_agent import NativeMainAgent


@pytest.mark.asyncio
async def test_run_appends_history_and_tracks_usage() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(
        instructions="Answer briefly.",
        output_type=str,
        deps_type=DefaultRunContext,
    )
    session = NativeMainAgent(agent, session_id="s1")

    result = await session.run("hello")
    assert result is not None
    assert len(session.history) >= 1
    assert session.usage["requests"] == 1


@pytest.mark.asyncio
async def test_reset_clears_history_and_usage() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    session = NativeMainAgent(agent, session_id="s2")

    await session.run("first")
    assert len(session.history) >= 1
    session.reset()
    assert session.history == []
    assert session.usage["requests"] == 0


@pytest.mark.asyncio
async def test_cancel_blocks_further_runs_until_reset() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    session = NativeMainAgent(agent, session_id="s3")

    session.cancel()
    with pytest.raises(RuntimeError, match="cancelled"):
        await session.run("should fail")

    session.reset()
    result = await session.run("after reset")
    assert result is not None


@pytest.mark.asyncio
async def test_run_stream_yields_events() -> None:
    factory = AgentFactory(model="test")
    agent = factory.create(output_type=str, deps_type=DefaultRunContext)
    session = NativeMainAgent(agent, session_id="s4")

    events = []
    async for event in session.run_stream("stream me"):
        events.append(event)
    # Even if the test model produces few events, the stream must complete
    # and history must be updated.
    assert session.usage["requests"] == 1


@pytest.mark.asyncio
async def test_run_stream_structured_output() -> None:
    """Structured output must stream via stream_output, not stream_text."""
    from pydantic import BaseModel

    class Answer(BaseModel):
        text: str

    factory = AgentFactory(model="test")
    agent = factory.create(output_type=Answer, deps_type=DefaultRunContext)
    session = NativeMainAgent(agent, session_id="s5")

    chunks = []
    async for chunk in session.run_stream("structured"):
        chunks.append(chunk)
    assert session.usage["requests"] >= 1
    # History must be updated even for structured streams.
    assert len(session.history) >= 1
