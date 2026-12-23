"""Embedded browser session isolation, one-use tickets and server-side leases."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from cli_agent.interfaces.agent_api import AgentApiService, create_app
from cli_agent.interfaces.web_ui_sessions import (
    BrowserSessionRegistry, LEASE_TTL_SECONDS, SessionOccupiedError,
)


class _Agent:
    def __init__(self, session):
        self.session = session
        self.history = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.closed = True

    async def ask(self, prompt):
        self.history.append(prompt)
        return "reply " + prompt

    def working_messages_snapshot(self):
        return [{"role": "user", "content": x} for x in self.history]

    def tool_states_snapshot(self):
        return []

    def context_states_snapshot(self):
        return []

    def okf_status_snapshot(self):
        return {"configured": False, "enabled": False}

    def token_usage_text(self):
        return "0 tokens"

    def reset_history(self):
        self.history.clear()


def _headers(lease=None, *, origin=None):
    result = {
        "Authorization": "Bearer browser-secret",
        "X-Cli-Agent-Browser": "1",
    }
    if lease is not None:
        result["X-Cli-Agent-Lease"] = lease
    if origin is not None:
        result["Origin"] = origin
    return result


@pytest.mark.asyncio
async def test_two_independent_sessions_reopen_without_shared_access():
    agents = []
    def factory(session):
        agent = _Agent(session)
        agents.append(agent)
        return agent

    service = AgentApiService(factory)
    initial = await service.create()
    agents[0]._skills = SimpleNamespace(
        active={"table-tennis": "private instructions"},
        catalog={"table-tennis": object(), "pdf": object()},
    )
    registry = BrowserSessionRegistry(service, initial.id)
    origin = "http://127.0.0.1:9191"
    ui = {
        "token": "browser-secret",
        "origin": origin,
        "session_id": initial.id,
        "registry": registry,
        "info": {"model": "test", "workspace": ".", "mcp_servers": []},
        "shutdown": lambda: None,
    }
    app = create_app(service, ui=ui)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin
        ) as client:
            a = (await client.post(
                "/ui/bootstrap", headers=_headers(origin=origin), json={}
            )).json()
            assert a["session_id"] == initial.id
            assert a["active_skills"] == ["table-tennis"]
            assert a["available_skills"] == ["pdf", "table-tennis"]
            assert "private instructions" not in json.dumps(a)
            lease_a = a["lease"]
            assert (await client.post(
                "/ui/bootstrap", headers=_headers(origin=origin), json={}
            )).status_code == 409

            created = await client.post(
                "/ui/sessions", headers=_headers(origin=origin), json={}
            )
            assert created.status_code == 201
            b_id = created.json()["session_id"]
            assert b_id != initial.id
            ticket = created.json()["ticket"]
            b = await client.post(
                "/ui/bootstrap", headers=_headers(origin=origin), json={"ticket": ticket}
            )
            assert b.status_code == 200
            lease_b = b.json()["lease"]
            assert b.json()["active_skills"] == []
            assert b.json()["available_skills"] == []
            assert (await client.post(
                "/ui/bootstrap", headers=_headers(origin=origin),
                json={"ticket": ticket},
            )).status_code == 400

            # A browser credential alone is insufficient for session APIs.
            assert (await client.get(
                f"/sessions/{initial.id}/working-context", headers=_headers()
            )).status_code == 403
            assert (await client.get(
                f"/sessions/{initial.id}/working-context", headers=_headers(lease_b)
            )).status_code == 403
            assert (await client.get(
                f"/sessions/{b_id}/working-context", headers=_headers(lease_a)
            )).status_code == 403

            # Working-context refresh reflects the actual session state.
            agents[0]._skills.active["pdf"] = "private PDF instructions"
            context = (await client.get(
                f"/sessions/{initial.id}/working-context", headers=_headers(lease_a)
            )).json()
            assert context["active_skills"] == ["pdf", "table-tennis"]
            assert "private PDF instructions" not in json.dumps(context)

            # Independent browser tabs communicate via canonical AG-UI.
            runs = await asyncio.gather(
                client.post("/ag-ui", json={
                    "threadId": initial.id, "runId": "run-alpha",
                    "protocolVersion": "1.0",
                    "messages": [{"id": "a", "role": "user", "content": "Alpha"}],
                }, headers={**_headers(lease_a, origin=origin),
                            "Accept": "text/event-stream"}),
                client.post("/ag-ui", json={
                    "threadId": b_id, "runId": "run-beta",
                    "protocolVersion": "1.0",
                    "messages": [{"id": "b", "role": "user", "content": "Beta"}],
                }, headers={**_headers(lease_b, origin=origin),
                            "Accept": "text/event-stream"}),
            )
            assert all(x.status_code == 200 for x in runs)
            assert all("RUN_FINISHED" in x.text for x in runs)
            assert agents[0].history == ["Alpha"]
            assert agents[1].history == ["Beta"]

            listed = (await client.get("/ui/sessions", headers=_headers())).json()["sessions"]
            assert len(listed) == 2
            assert all(item["occupied"] for item in listed)
            assert (await client.post(
                f"/ui/sessions/{initial.id}/ticket",
                headers=_headers(origin=origin), json={},
            )).status_code == 409
            assert (await client.delete(
                f"/ui/sessions/{b_id}", headers=_headers(origin=origin)
            )).status_code == 409

            # Close a tab without deleting its agent session.
            released = await client.post(
                "/ui/release", headers=_headers(lease_a, origin=origin),
                json={"session_id": initial.id},
            )
            assert released.status_code == 204
            assert (await client.post(
                "/ui/heartbeat", headers=_headers(lease_a, origin=origin),
                json={"session_id": initial.id},
            )).status_code == 409
            invitation = await client.post(
                f"/ui/sessions/{initial.id}/ticket",
                headers=_headers(origin=origin), json={},
            )
            assert invitation.status_code == 200
            reopened = await client.post(
                "/ui/bootstrap", headers=_headers(origin=origin),
                json={"ticket": invitation.json()["ticket"]},
            )
            assert reopened.status_code == 200
            assert reopened.json()["session_id"] == initial.id
            assert reopened.json()["lease"] != lease_a

            # The browser cannot delete a session belonging to another active tab.
            assert (await client.delete(
                f"/ui/sessions/{b_id}", headers=_headers(origin=origin)
            )).status_code == 409
            assert (await client.post(
                "/ui/release", headers=_headers(lease_b, origin=origin),
                json={"session_id": b_id},
            )).status_code == 204
            assert (await client.delete(
                f"/ui/sessions/{b_id}", headers=_headers(origin=origin)
            )).status_code == 204
            assert b_id not in service.sessions
            assert initial.id in service.sessions
            assert (await client.delete(
                f"/ui/sessions/{initial.id}",
                headers=_headers(reopened.json()["lease"], origin=origin),
            )).status_code == 204
            assert initial.id not in service.sessions
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_registry_lease_expiration_and_single_use_ticket():
    service = AgentApiService(lambda session: _Agent(session))
    initial = await service.create()
    registry = BrowserSessionRegistry(service, initial.id)
    try:
        ticket = registry.invitation(initial.id)
        sid, token = registry.redeem(ticket)
        assert sid == initial.id
        with pytest.raises(ValueError):
            registry.redeem(ticket)
        with pytest.raises(SessionOccupiedError):
            registry.claim(initial.id)
        assert registry.is_owner(initial.id, token)
        registry._leases[initial.id].last_seen -= LEASE_TTL_SECONDS + 1
        assert not registry.is_owner(initial.id, token)
        new_token = registry.claim(initial.id)
        assert new_token != token
        assert not registry.release(initial.id, token)
        assert registry.release(initial.id, new_token)
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_initial_contexts_do_not_share_mcp_startup_deadline():
    """After MCP startup, slow initial contexts must not consume its 30s budget."""
    gate = asyncio.Event()
    started = asyncio.Event()

    class SlowContextAgent(_Agent):
        async def ask(self, prompt):
            if prompt.startswith("add_web_context "):
                started.set()
                await gate.wait()
            return await super().ask(prompt)

    service = AgentApiService(
        lambda session: SlowContextAgent(session),
        initial_commands=("add_web_context https://example.com/first",
                          "add_web_context https://example.com/second"),
    )
    creation = asyncio.create_task(service.create())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert len(service.sessions) == 1
        pending_session = next(iter(service.sessions.values()))
        assert pending_session._startup_ready.done()
        assert not pending_session._ready.done()
        assert not creation.done()
        gate.set()
        session = await asyncio.wait_for(creation, timeout=2)
        assert session.initial_messages == [
            "reply add_web_context https://example.com/first",
            "reply add_web_context https://example.com/second",
        ]
    finally:
        gate.set()
        await service.shutdown()


@pytest.mark.asyncio
async def test_browser_reconnect_is_private_and_requires_tab_lease():
    service = AgentApiService(lambda session: _Agent(session))
    session = await service.create()
    origin = "http://127.0.0.1:9191"
    ui = {
        "token": "browser-secret", "origin": origin,
        "session_id": session.id,
        "registry": BrowserSessionRegistry(service, session.id),
        "info": {"model": "test", "workspace": ".", "mcp_servers": []},
        "shutdown": lambda: None,
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
            base_url=origin,
        ) as client:
            auth = _headers(origin=origin)
            claim = await client.post("/ui/bootstrap", headers=auth, json={})
            lease = claim.json()["lease"]
            run = await client.post("/ag-ui", headers={
                **_headers(lease, origin=origin), "Accept": "text/event-stream",
            }, json={
                "threadId": session.id, "runId": "reconnect-test",
                "protocolVersion": "1.0",
                "messages": [{"id": "m", "role": "user", "content": "hello"}],
            })
            assert run.status_code == 200
            url = f"/ui/reconnect/{session.id}/reconnect-test"
            assert (await client.get(url, headers=_headers())).status_code == 403
            assert (await client.get(url, headers=_headers("incorrect"))).status_code == 403
            good = await client.get(url, headers=_headers(lease))
            assert good.status_code == 200
            assert "RUN_FINISHED" in good.text
            assert (await client.get(url, headers={
                **_headers(lease), "Last-Event-ID": "invalid"
            })).status_code == 400
            assert (await client.get(
                f"/ui/reconnect/{session.id}/nonexistent",
                headers=_headers(lease),
            )).status_code == 404
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_browser_agui_run_limit_keeps_heartbeats_available():
    from cli_agent.interfaces.agent_api import MAX_CONCURRENT_BROWSER_RUNS
    gate = asyncio.Event()

    class SlowAgent(_Agent):
        async def ask(self, prompt):
            await gate.wait()
            return await super().ask(prompt)

    service = AgentApiService(lambda session: SlowAgent(session))
    sessions = [await service.create() for _ in range(5)]
    registry = BrowserSessionRegistry(service, sessions[0].id)
    for session in sessions[1:]:
        registry.register(session.id)
    origin = "http://127.0.0.1:9191"
    ui = {"token": "browser-secret", "origin": origin,
          "session_id": sessions[0].id, "registry": registry,
          "info": {"model": "test", "workspace": ".", "mcp_servers": []},
          "shutdown": lambda: None}
    async def agui(client, session_id, lease, index):
        return await client.post("/ag-ui", json={
            "threadId": session_id, "runId": f"run-{index}",
            "protocolVersion": "1.0",
            "messages": [{"id": "u", "role": "user", "content": "hello"}],
        }, headers={**_headers(lease, origin=origin),
                    "Accept": "text/event-stream"})
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
            base_url=origin,
        ) as client:
            leases = []
            for session in sessions:
                response = await client.post(
                    "/ui/bootstrap", json={"session_id": session.id},
                    headers=_headers(origin=origin),
                )
                assert response.status_code == 200
                leases.append(response.json()["lease"])
            tasks = [asyncio.create_task(
                agui(client, session.id, lease, idx)
            ) for idx, (session, lease) in enumerate(
                zip(sessions[:MAX_CONCURRENT_BROWSER_RUNS],
                    leases[:MAX_CONCURRENT_BROWSER_RUNS])
            )]
            try:
                for _ in range(200):
                    if all(session._busy for session in sessions[:4]):
                        break
                    await asyncio.sleep(0.005)
                assert all(session._busy for session in sessions[:4])
                fifth = await agui(client, sessions[4].id, leases[4], 4)
                assert fifth.status_code == 429
                assert sessions[4]._run is None
                assert (await client.post(
                    "/ui/heartbeat", json={"session_id": sessions[4].id},
                    headers=_headers(leases[4], origin=origin),
                )).status_code == 204
                assert (await client.get("/ui/sessions",
                                         headers=_headers())).status_code == 200
            finally:
                gate.set()
                done = await asyncio.gather(*tasks)
                assert all(resp.status_code == 200 for resp in done)
            accepted = await agui(client, sessions[4].id, leases[4], 5)
            assert accepted.status_code == 200
    finally:
        gate.set()
        await service.shutdown()


@pytest.mark.asyncio
async def test_abandoned_approval_session_can_be_reopened_or_deleted_without_stopping_others():
    """A paused approval is busy but must remain recoverable after tab release."""
    class ApprovalAgent(_Agent):
        async def ask(self, prompt):
            if prompt == "needs approval":
                self.session.agent._agui_approval_call_id = "approval-call"
                approved = await self.session.approve("os__write_file", {"path": "test.txt"})
                return f"approved={approved}"
            return await super().ask(prompt)

    service = AgentApiService(lambda session: ApprovalAgent(session))
    first = await service.create()
    registry = BrowserSessionRegistry(service, first.id)
    origin = "http://127.0.0.1:9191"
    ui = {
        "token": "browser-secret", "origin": origin, "session_id": first.id,
        "registry": registry,
        "info": {"model": "test", "workspace": ".", "mcp_servers": []},
        "shutdown": lambda: None,
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
            base_url=origin,
        ) as client:
            claimed = await client.post("/ui/bootstrap", json={},
                                        headers=_headers(origin=origin))
            lease = claimed.json()["lease"]
            second_response = await client.post(
                "/ui/sessions", json={}, headers=_headers(origin=origin)
            )
            assert second_response.status_code == 201
            second = second_response.json()["session_id"]
            response = await client.post("/ag-ui", json={
                "threadId": first.id, "runId": "approval-run",
                "protocolVersion": "1.0",
                "messages": [{"id": "u", "role": "user",
                              "content": "needs approval"}],
            }, headers={
                **_headers(lease, origin=origin), "Accept": "text/event-stream",
            })
            assert response.status_code == 200
            events = [
                json.loads(line.removeprefix("data: "))
                for line in response.text.splitlines()
                if line.startswith("data: ")
            ]
            assert events[-1]["type"] == "RUN_FINISHED"
            assert events[-1]["outcome"]["type"] == "interrupt"
            assert first._busy
            assert first._pending_interrupt is not None

            assert (await client.post("/ui/release", json={"session_id": first.id},
                                      headers=_headers(lease, origin=origin))).status_code == 204
            listed = (await client.get("/ui/sessions", headers=_headers())).json()["sessions"]
            paused = next(entry for entry in listed if entry["session_id"] == first.id)
            assert paused["busy"] is True
            assert paused["approval_pending"] is True
            assert paused["occupied"] is False

            ticket_response = await client.post(
                f"/ui/sessions/{first.id}/ticket", json={},
                headers=_headers(origin=origin),
            )
            assert ticket_response.status_code == 200
            reopened = await client.post(
                "/ui/bootstrap", json={"ticket": ticket_response.json()["ticket"]},
                headers=_headers(origin=origin),
            )
            assert reopened.status_code == 200
            assert reopened.json()["pending_interrupt"] is not None

            # An occupied session cannot be deleted without its tab lease.
            assert (await client.delete(f"/ui/sessions/{first.id}",
                                        headers=_headers(origin=origin))).status_code == 409
            assert (await client.delete(
                f"/ui/sessions/{first.id}",
                headers=_headers(reopened.json()["lease"], origin=origin),
            )).status_code == 204
            assert first.id not in service.sessions
            assert second in service.sessions
            assert (await client.get("/ui/sessions",
                                     headers=_headers())).status_code == 200
    finally:
        await service.shutdown()
