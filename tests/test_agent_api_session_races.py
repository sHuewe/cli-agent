"""Deterministic race tests for the API session and AG-UI lifecycle."""
from __future__ import annotations

import asyncio

import pytest

from cli_agent.interfaces.agent_api import AgentApiService, AgentSession


class ControlledAgent:
    def __init__(self, session, started, release):
        self.session = session
        self.started = started
        self.release = release
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.closed = True

    async def ask(self, prompt):
        if prompt == "hold":
            self.started.set()
            await self.release.wait()
        return "ok:" + prompt


async def _until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_cancel_inflight_run_keeps_worker_and_next_run_usable():
    started, release = asyncio.Event(), asyncio.Event()
    agents = []
    def factory(session):
        agent = ControlledAgent(session, started, release)
        agents.append(agent)
        return agent
    service = AgentApiService(factory)
    session = await service.create()
    try:
        current = session.submit("hold")
        await asyncio.wait_for(started.wait(), timeout=5)
        with pytest.raises(RuntimeError, match="Kein passender"):
            session.cancel_run(thread_id=session.id, run_id="stale-run")
        assert not current.cancel_requested
        session.cancel_run(thread_id=session.id, run_id=current.id)
        session.cancel_run(thread_id=session.id, run_id=current.id)
        await _until(lambda: current.done and not session._busy)
        assert current.status == "cancelled"
        assert not agents[0].closed
        next_run = session.submit("next")
        await _until(lambda: next_run.done)
        assert next_run.answer == "ok:next"
        assert next_run.status == "completed"
        assert current.status == "cancelled"
    finally:
        release.set()
        await service.shutdown()
    assert agents[0].closed
    assert not service.sessions


@pytest.mark.asyncio
async def test_shutdown_during_inflight_run_closes_worker_and_rejects_new_sessions():
    started, release = asyncio.Event(), asyncio.Event()
    agents = []
    def factory(session):
        agent = ControlledAgent(session, started, release)
        agents.append(agent)
        return agent
    service = AgentApiService(factory)
    session = await service.create()
    active = session.submit("hold")
    await asyncio.wait_for(started.wait(), timeout=5)
    try:
        await asyncio.wait_for(service.shutdown(), timeout=5)
        assert active.done
        assert active.status == "cancelled"
        assert agents[0].closed
        assert not service.sessions
        with pytest.raises(RuntimeError, match="beendet"):
            await service.create()
    finally:
        release.set()
        await service.shutdown()


@pytest.mark.asyncio
async def test_concurrent_same_thread_resolution_survives_waiter_cancellation(monkeypatch):
    original_start = AgentSession.start
    entering = asyncio.Event()
    release = asyncio.Event()
    created = []

    async def gated_start(self):
        entering.set()
        await release.wait()
        return await original_start(self)

    def factory(session):
        agent = ControlledAgent(session, asyncio.Event(), asyncio.Event())
        created.append(agent)
        return agent

    monkeypatch.setattr(AgentSession, "start", gated_start)
    service = AgentApiService(factory)
    first = asyncio.create_task(service.resolve_agui_thread("shared-thread"))
    try:
        await asyncio.wait_for(entering.wait(), timeout=5)
        second = asyncio.create_task(service.resolve_agui_thread("shared-thread"))
        await _until(lambda: len(service._agui_thread_inits) == 1)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        resolved = await asyncio.wait_for(second, timeout=5)
        assert service._agui_threads["shared-thread"] == resolved.id
        assert len(service.sessions) == 1
        assert len(created) == 1
        assert await service.resolve_agui_thread("shared-thread") is resolved
        assert not service._agui_thread_inits
    finally:
        release.set()
        await service.shutdown()
    assert created[0].closed


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [True, False])
async def test_manual_pause_preserves_native_main_run_and_evidence_write_window(tmp_path, resume):
    from types import SimpleNamespace
    from test_agent import RecordingModel
    from cli_agent.runtime.agent import CliAgent

    started, release = asyncio.Event(), asyncio.Event()

    class Model(RecordingModel):
        async def chat(self, messages, tools, *, think=None):
            self.calls.append((messages.copy(), tools.copy()))
            if len(self.calls) == 1:
                started.set()
                await release.wait()
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "finding", "function": {"name": "agent__add_evidence", "arguments": {
                        "id": "initial", "type": "observation", "statement": "Model finding",
                        "source_refs": ["C1"],
                    }}},
                ]}
            return {"role": "assistant", "content": "finished"}

    class Agent(CliAgent):
        async def __aenter__(self):
            self._exit_stack = SimpleNamespace()
            return self

        async def __aexit__(self, *_):
            pass

    model = Model()
    service = AgentApiService(lambda session: Agent(tmp_path, model, (), evidence_enabled=True))
    session = await service.create()
    try:
        run = session.submit("task", agui=True, thread_id="thread", run_id="first")
        await asyncio.wait_for(started.wait(), timeout=5)
        assert not session.evidence_snapshot()["editable"]
        with pytest.raises(RuntimeError):
            session.request_pause(thread_id="other", run_id=run.id)
        session.request_pause(thread_id="thread", run_id=run.id)
        assert not session.evidence_snapshot()["editable"]
        release.set()
        await _until(lambda: run.done)
        assert run.status == "interrupted", run.error
        interrupt = run.events[-1][1]["outcome"]["interrupts"][0]
        assert interrupt["reason"] == "user_pause"
        assert not interrupt.get("toolCallId")
        assert session.evidence_snapshot()["editable"]
        assert len(model.calls) == 1
        body = {"id": "human", "type": "observation", "statement": "Manual correction XYZ", "source_refs": []}
        session.mutate_evidence("POST", body)
        assert session.agent._evidence_state.evidences["human"]["validation_status"] == "user_provided"
        with pytest.raises(ValueError, match="Interrupt ID"):
            session.resume_agui(thread_id="thread", run_id="second", response={"interruptId": "wrong"})
        resumed = session.resume_agui(thread_id="thread", run_id="second", response={
            "interruptId": interrupt["id"], "status": "resolved" if resume else "cancelled",
            **({"payload": {}} if resume else {}),
        })
        assert not session.evidence_snapshot()["editable"]
        await asyncio.sleep(0)
        assert len(model.calls) == 1
        resumed.listeners += 1
        resumed.subscriber_ready.set()
        await _until(lambda: resumed.done and not session._busy)
        assert resumed.status == ("completed" if resume else "cancelled"), resumed.error
        assert session.evidence_snapshot()["editable"]
        if resume:
            assert len(model.calls) == 2
            assert "Manual correction XYZ" in str(model.calls[-1][0])
        else:
            assert len(model.calls) == 1
        assert sum(m["role"] == "user" for m in session.ui_messages) == 1
        next_run = session.submit("next")
        await _until(lambda: next_run.done)
        assert next_run.status == "completed"
    finally:
        release.set()
        await service.shutdown()
