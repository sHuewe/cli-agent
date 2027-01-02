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


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [True, False])
async def test_manual_pause_preserves_native_sub_run_and_readonly_evidence(tmp_path, resume):
    """Use real native delegation and AG-UI tool events, not a stand-in loop."""
    import json
    from types import SimpleNamespace
    from test_agent import RecordingModel
    from cli_agent.runtime.agent import CliAgent

    started, release = asyncio.Event(), asyncio.Event()

    class Model(RecordingModel):
        async def chat(self, messages, tools, *, think=None):
            self.calls.append((messages.copy(), tools.copy()))
            if len(self.calls) == 1:
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "delegate", "function": {"name": "agent__start_sub_run", "arguments": {
                        "task": "Verify a narrowly scoped observation from the user.",
                        "skills": [],
                    }}},
                ]}
            if len(self.calls) == 2:
                # The outer delegation tool has emitted START but not END.
                assert session._opened_tool_calls == {"delegate": "agent__start_sub_run"}
                assert session.agent._coordinator_evidence_state is not None
                started.set()
                await release.wait()
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "finding", "function": {"name": "agent__add_evidence", "arguments": {
                        "id": "delegated", "type": "observation", "statement": "Delegated finding",
                        "source_refs": ["C1"],
                    }}},
                ]}
            if getattr(session.agent, "_coordinator_evidence_state", None) is not None:
                return {"role": "assistant", "content": json.dumps({
                    "status": "completed", "summary": "Verified delegated observation",
                    "evidence_ids": ["delegated"], "confidence": "high", "uncertainties": [],
                })}
            return {"role": "assistant", "content": "finished"}

    class Agent(CliAgent):
        async def __aenter__(self):
            self._exit_stack = SimpleNamespace()
            return self

        async def __aexit__(self, *_):
            pass

    model = Model()

    def factory(owner):
        agent = Agent(tmp_path, model, (), evidence_enabled=True)
        # Delegation is offered only for a session with execution tools.
        # This unused catalog entry supplies that capability without I/O.
        agent._active_servers.add("fixture")
        agent._server_tools["fixture"] = [{
            "type": "function", "function": {"name": "fixture__read",
                "description": "Fixture", "parameters": {"type": "object", "properties": {}}},
        }]
        agent.event_callback = owner.on_agent_event
        return agent

    service = AgentApiService(factory)
    session = await service.create()
    try:
        parent = session.agent._evidence_state
        run = session.submit("task", agui=True, thread_id="thread", run_id="first")
        await _until(lambda: started.is_set() or run.done)
        assert started.is_set(), run.error
        session.request_pause(thread_id="thread", run_id=run.id)
        release.set()
        await _until(lambda: run.done)
        assert run.status == "interrupted", run.error
        interrupt = run.events[-1][1]["outcome"]["interrupts"][0]
        assert interrupt["reason"] == "user_pause"
        assert not interrupt.get("toolCallId")
        assert len(model.calls) == 2  # child tool finished, no next model request
        record, = session.agent._sub_runs
        assert record["status"] == "running"
        assert record["evidence_state"] is session.agent._evidence_state
        assert session.agent._coordinator_evidence_state is parent
        assert not session.evidence_snapshot()["editable"]
        child = session.evidence_snapshot(record["id"])
        assert not child["editable"]
        assert [item["id"] for item in child["evidences"]] == ["delegated"]
        assert not session.evidence_snapshot()["evidences"]
        with pytest.raises(RuntimeError, match="Cannot edit evidence during a delegated run"):
            session.mutate_evidence("POST", {
                "id": "human", "type": "observation", "statement": "Manual correction",
                "source_refs": [],
            })
        # The old AG-UI segment must close each declared tool call before
        # interrupt. Completion of the outer tool is deferred until resume.
        delegation_events = [e["type"] for _, e in run.events if e.get("toolCallId") == "delegate"]
        assert delegation_events == ["TOOL_CALL_START", "TOOL_CALL_END"]
        assert not session._opened_tool_calls

        resumed = session.resume_agui(thread_id="thread", run_id="second", response={
            "interruptId": interrupt["id"], "status": "resolved" if resume else "cancelled",
            **({"payload": {}} if resume else {}),
        })
        await asyncio.sleep(0)
        assert len(model.calls) == 2  # wait for the new SSE subscriber
        session.subscribe(resumed)
        await _until(lambda: resumed.done and not session._busy)
        assert resumed.status == ("completed" if resume else "cancelled"), resumed.error
        assert session.agent._evidence_state is parent
        assert session.agent.model_client is model
        assert not hasattr(session.agent, "_coordinator_evidence_state")
        assert not session._opened_tool_calls
        assert session.evidence_snapshot()["editable"]
        assert record["status"] == ("completed" if resume else "failed")
        delegation_results = [e["type"] for _, e in resumed.events if e.get("toolCallId") == "delegate"]
        if resume:
            assert len(model.calls) == 4
            assert "delegated" in parent.evidences
            assert delegation_results == ["TOOL_CALL_RESULT"]
        else:
            assert len(model.calls) == 2
            assert "delegated" not in parent.evidences
            assert not delegation_results
        assert sum(m["role"] == "user" for m in session.ui_messages) == 1
        next_run = session.submit("next")
        await _until(lambda: next_run.done)
        assert next_run.status == "completed"
    finally:
        release.set()
        await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("delegated,opened", [
    (False, [("outer", "agent__start_sub_run")]),
    (True, [("outer", "agent__start_sub_run"), ("write", "os__write_file")]),
    (True, [("write", "os__write_file")]),
    (True, [("first", "agent__start_sub_run"), ("second", "agent__start_sub_run")]),
])
async def test_pause_checkpoint_does_not_suspend_unsettled_tool_effects(delegated, opened):
    """Only one genuine enclosing delegation call may bypass the open guard."""
    from types import SimpleNamespace
    from cli_agent.interfaces.agent_api import AgentRun

    session = AgentSession(lambda _: None)
    session.agent = SimpleNamespace(_coordinator_evidence_state=object() if delegated else None)
    session._busy = True
    run = session._run = AgentRun(id="run", thread_id="thread", prompt="task", agui=True, status="running")
    for call_id, name in opened:
        await session.on_agent_event("tool_started", {"call_id": call_id, "tool": name})
    session.request_pause(thread_id="thread", run_id="run")
    await asyncio.wait_for(session.pause_checkpoint(), timeout=1)
    assert session._pause_requested
    assert session._pause_gate is None
    assert run.status == "running"
    assert session._opened_tool_calls == dict(opened)
    assert all(event["type"] == "TOOL_CALL_START" for _, event in run.events)
