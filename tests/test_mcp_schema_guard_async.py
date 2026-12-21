"""Async schema validators keep the loop responsive and admission bounded."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from cli_agent.security import mcp_schema_guard as guard


@pytest.mark.asyncio
async def test_async_validators_preserve_real_worker_validation():
    schema = {"type": "object", "properties": {"q": {"type": "string"}},
              "required": ["q"], "additionalProperties": False}
    await guard.validate_mcp_server_metadata_async(
        server_name="test", instructions=None,
        tools=[SimpleNamespace(name="search", description="", inputSchema=schema)],
    )
    assert await guard.validate_mcp_tool_arguments_async(
        tool_name="test__search", schema=schema, arguments={"q": "ok"},
    ) is None
    assert "validator=type" in await guard.validate_mcp_tool_arguments_async(
        tool_name="test__search", schema=schema, arguments={"q": 42},
    )


@pytest.mark.asyncio
async def test_cancelled_validation_keeps_admission_until_worker_finishes(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    invocations = []
    effects = []
    event_loop_thread = threading.get_ident()

    def slow_guard(**kwargs):
        assert threading.get_ident() != event_loop_thread
        invocations.append(kwargs["tool_name"])
        entered.set()
        try:
            assert release.wait(5), "test must release the validator"
        finally:
            completed.set()

    monkeypatch.setattr(guard, "validate_mcp_tool_arguments", slow_guard)

    async def validate_then_dispatch(name):
        await guard.validate_mcp_tool_arguments_async(tool_name=name, schema={}, arguments={})
        effects.append(name)

    running = asyncio.create_task(validate_then_dispatch("running"))
    queued = None
    try:
        # This heartbeat can execute while the worker is blocked.
        async with asyncio.timeout(3):
            while not entered.is_set():
                await asyncio.sleep(.01)
        assert not completed.is_set()
        queued = asyncio.create_task(validate_then_dispatch("queued"))
        await asyncio.sleep(.03)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        monkeypatch.setattr(guard, "MCP_SCHEMA_ARGUMENT_TIMEOUT_SECONDS", .05)
        with pytest.raises(RuntimeError, match="admission.*time limit"):
            await validate_then_dispatch("busy")
        assert invocations == ["running"]
        assert not effects
    finally:
        release.set()
        if not running.done():
            running.cancel()
        if queued is not None and not queued.done():
            queued.cancel()
        async with asyncio.timeout(3):
            while not completed.is_set():
                await asyncio.sleep(.01)
    monkeypatch.setattr(guard, "MCP_SCHEMA_ARGUMENT_TIMEOUT_SECONDS", 3)
    await validate_then_dispatch("next")
    assert invocations == ["running", "next"]
    assert effects == ["next"]
