"""Saved session round trips, limits, isolation and browser authorization."""
from __future__ import annotations

import json
import uuid

import httpx
import pytest

from cli_agent.interfaces.agent_api import AgentApiService, create_app
from cli_agent.interfaces.session_persistence import SessionPersistence
from cli_agent.interfaces.web_ui_sessions import BrowserSessionRegistry
from cli_agent.state.product_evidence import ProductEvidenceSession


class FakeAgent:
    def __init__(self):
        self.history = []
        self._evidence_state = ProductEvidenceSession()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def ask(self, prompt):
        self.history.extend([{"role": "user", "content": prompt},
                             {"role": "assistant", "content": "answer"}])
        return "answer"


def test_save_load_delete_durable_state(tmp_path):
    storage = SessionPersistence(tmp_path)
    class FakeSession:
        _busy = False
        _closed = False
        _pending_interrupt = None
        agent = FakeAgent()
        ui_messages = [{"role": "user", "content": "Q"},
                       {"role": "assistant", "content": "A"}]
        agui_messages = []
    session = FakeSession()
    session.agent.history = list(session.ui_messages)
    state = session.agent._evidence_state
    state.tool_results["call-1"] = {
        "source_ref": "S1", "tool_name": "data__aggregate",
        "workspace_path": ".cli-agent/mcp-data-123/result.csv",
    }
    state._next_source_number = 2
    state.evidences["e1"] = {
        "id": "e1", "type": "observation", "statement": "Value is 3",
        "tool_calls": [{"call_id": "call-1", "source_ref": "S1",
                        "tool_name": "data__aggregate", "description": "Aggregated values",
                        "workspace_path": ".cli-agent/mcp-data-123/result.csv"}],
        "plan_step_id": "step-1",
    }
    saved = storage.save(session, "Energy analysis")
    assert saved["name"] == "Energy analysis"
    assert len(storage.list()) == 1
    restored = storage.load(saved["id"])
    assert restored["history"] == session.agent.history
    assert restored["ui_messages"] == session.ui_messages
    assert restored["evidence"].evidences["e1"]["statement"] == "Value is 3"
    assert "plan_step_id" not in restored["evidence"].evidences["e1"]
    assert "workspace_path" not in restored["evidence"].tool_results["call-1"]
    assert "workspace_path" not in restored["evidence"].evidences["e1"]["tool_calls"][0]
    assert restored["evidence"]._next_source_number == 2

    saved2 = storage.save(session, "Renamed analysis", snapshot_id=saved["id"])
    assert saved2["id"] == saved["id"]
    assert storage.list()[0]["name"] == "Renamed analysis"
    storage.delete(saved["id"])
    assert storage.list() == []


def test_snapshot_rejects_unsafe_path_and_invalid_messages(tmp_path):
    storage = SessionPersistence(tmp_path)
    with pytest.raises(ValueError):
        storage.load("../escape")
    with pytest.raises(ValueError):
        storage.delete("x" * 32)
    class Session:
        _busy = False
        _closed = False
        _pending_interrupt = None
        agent = FakeAgent()
        ui_messages = []
        agui_messages = []
    session = Session()
    session.agent.history = [{"role": "tool", "content": "raw tool output"}]
    with pytest.raises(ValueError):
        storage.save(session, "Bad messages")
    session.agent.history = []
    session._busy = True
    with pytest.raises(RuntimeError):
        storage.save(session, "Busy")
    session._busy = False
    snap = storage.save(session, "Safe")
    folder = tmp_path / ".cli-agent" / "sessions" / snap["id"]
    (folder / "session.json").unlink()
    (folder / "session.json").symlink_to(tmp_path / "external.json")
    with pytest.raises(ValueError):
        storage.load(snap["id"])


@pytest.mark.asyncio
async def test_browser_save_and_restore_requires_owning_lease(tmp_path):
    storage = SessionPersistence(tmp_path)
    service = AgentApiService(lambda _session: FakeAgent(), session_storage=storage)
    original = await service.create()
    registry = BrowserSessionRegistry(service, original.id)
    origin = "http://127.0.0.1:9191"
    ui = {
        "token": "browser-secret", "origin": origin,
        "session_id": original.id, "registry": registry,
        "info": {"model": "test", "workspace": ".", "mcp_servers": []},
        "shutdown": lambda: None,
    }
    headers = {"Authorization": "Bearer browser-secret",
               "X-Cli-Agent-Browser": "1", "Origin": origin}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(service, ui=ui)),
                                    base_url=origin) as client:
            boot = await client.post("/ui/bootstrap", headers=headers, json={})
            lease = boot.json()["lease"]
            save = {"session_id": original.id, "name": "My project"}
            assert (await client.post("/ui/saved-sessions", headers=headers,
                                      json=save)).status_code == 403
            own = {**headers, "X-Cli-Agent-Lease": lease}
            response = await client.post("/ui/saved-sessions", headers=own, json=save)
            assert response.status_code == 201, response.text
            snapshot_id = response.json()["id"]
            restored = await client.post(f"/ui/saved-sessions/{snapshot_id}/load",
                                         headers=headers, json={})
            assert restored.status_code == 201, restored.text
            restored_id = restored.json()["session_id"]
            assert restored_id != original.id
            assert restored_id in service.sessions
            assert storage.list()[0]["id"] == snapshot_id
            assert (await client.delete(f"/ui/saved-sessions/{snapshot_id}",
                                        headers=headers)).status_code == 204
            # Both the original and the restored live session referenced the
            # deleted snapshot. Neither may try to overwrite it on next save.
            assert original.saved_snapshot_id is None
            assert service.sessions[restored_id].saved_snapshot_id is None
            again = await client.post("/ui/saved-sessions", headers=own,
                                      json={"session_id": original.id,
                                            "name": "Saved again"})
            assert again.status_code == 201, again.text
            assert again.json()["id"] != snapshot_id
            ticket = restored.json()["ticket"]
            restored_boot = await client.post("/ui/bootstrap", headers=headers,
                                              json={"ticket": ticket})
            assert restored_boot.status_code == 200
            restored_lease = restored_boot.json()["lease"]
            saved_restored = await client.post(
                "/ui/saved-sessions",
                headers={**headers, "X-Cli-Agent-Lease": restored_lease},
                json={"session_id": restored_id, "name": "Restored and saved"},
            )
            assert saved_restored.status_code == 201, saved_restored.text
            assert saved_restored.json()["id"] not in {snapshot_id, again.json()["id"]}
    finally:
        await service.shutdown()


def test_restored_context_preview_uses_current_policy_and_saved_history():
    from cli_agent.runtime.agent_conversation import ConversationMixin

    class Agent(ConversationMixin):
        history = [
            {"role": "user", "content": "Earlier question"},
            {"role": "assistant", "content": "Earlier answer"},
        ]
        _evidence_state = ProductEvidenceSession()

        def _build_system_prompt(self):
            return "Current configured policy"

    agent = Agent()
    before = list(agent.history)
    preview = agent.restored_working_messages_snapshot()
    assert preview[0] == {"role": "system", "content": "Current configured policy"}
    assert preview[1:] == before
    preview[1]["content"] = "Modified preview"
    assert agent.history == before


@pytest.mark.asyncio
async def test_saved_session_working_context_shows_reconstructed_preview(tmp_path):
    class ContextAgent(FakeAgent):
        def __init__(self):
            super().__init__()
            # Simulate working messages from agent initial commands: they
            # must not leak into a restored session's diagnostic view.
            self._last_working_messages = [
                {"role": "user", "content": "Startup initialization"},
            ]
            self._last_working_tools = [{"type": "function"}]

        def working_messages_snapshot(self):
            if self._last_working_messages:
                return list(self._last_working_messages)
            # Evidence can generate a non-empty projection even when no
            # model loop has run yet. This must not mask restored history.
            return [{"role": "user", "content": "Evidence-only projection"}]

        def restored_working_messages_snapshot(self):
            return [
                {"role": "system", "content": "Current policy"},
                *self.history,
            ]

        def tool_states_snapshot(self):
            return []

        def context_states_snapshot(self):
            return []

        def okf_status_snapshot(self):
            return {"configured": False}

    storage = SessionPersistence(tmp_path)
    service = AgentApiService(lambda session: ContextAgent(), session_storage=storage)
    try:
        original = await service.create()
        original.agent.history = [
            {"role": "user", "content": "Saved question"},
            {"role": "assistant", "content": "Saved answer"},
        ]
        original.ui_messages[:] = list(original.agent.history)
        saved = storage.save(original, "Saved investigation")
        restored = await service.restore_saved_session(saved["id"])
        assert restored._restored_from_snapshot is True
        assert restored.agent._last_working_messages == []
        assert restored.agent._last_working_tools == []
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(service)),
            base_url="http://127.0.0.1",
        ) as client:
            url = f"/sessions/{restored.id}/working-context"
            resp = await client.get(
                url, headers={"Authorization": "Bearer " + service.token},
            )
            assert resp.status_code == 200, resp.text
            payload = resp.json()
            assert payload["restored_preview"] is True
            assert payload["messages"] == [
                {"role": "system", "content": "Current policy"},
                *original.agent.history,
            ]
            assert payload["tools"] == []
            # Once a real main loop has populated working messages, the
            # original diagnostics take precedence over the preview.
            restored.agent._last_working_messages = [
                {"role": "user", "content": "Actual model context"},
            ]
            resp = await client.get(
                url, headers={"Authorization": "Bearer " + service.token},
            )
            assert resp.status_code == 200
            assert resp.json()["restored_preview"] is False
            assert resp.json()["messages"] == restored.agent._last_working_messages
    finally:
        await service.shutdown()



def test_short_source_aliases_survive_saved_session(tmp_path):
    storage = SessionPersistence(tmp_path)

    class Session:
        _busy = False
        _closed = False
        _pending_interrupt = None
        agent = FakeAgent()
        ui_messages = []
        agui_messages = []

    session = Session()
    state = session.agent._evidence_state
    assert state.register_context("file", "uncited", "old") == "C1"
    state.begin_task()  # C1's snapshot is evicted, but its identity is reserved.
    ref = state.register_context("file", "ratings", "1134")
    assert ref == "C2"
    state.add_evidence({"id": "finding", "type": "observation",
                        "statement": "a finding", "source_refs": [ref]})
    state.sync_evidence_sources()
    assert state.evidence_source_refs["finding"] == "E1"
    saved = storage.save(session, "Short refs")
    restored = storage.load(saved["id"])["evidence"]
    restored.begin_task()
    assert restored.register_context("file", "uncited", "old") == "C1"
    assert restored.register_context("file", "ratings", "1134") == "C2"
    assert restored.register_context("file", "ratings", "new") == "C3"
    restored.sync_evidence_sources()
    assert restored.evidence_source_refs["finding"] == "E1"
    assert restored.evidences["finding"]["tool_calls"][0]["source_ref"] == "C2"


def test_load_legacy_hash_source_aliases(tmp_path):
    storage = SessionPersistence(tmp_path)

    class Session:
        _busy = False
        _closed = False
        _pending_interrupt = None
        agent = FakeAgent()
        ui_messages = []
        agui_messages = []

    session = Session()
    state = session.agent._evidence_state
    ref = state.register_context("file", "ratings", "1134")
    state.add_evidence({"id": "finding", "type": "observation",
                        "statement": "a finding", "source_refs": [ref]})
    saved = storage.save(session, "Legacy")
    path = tmp_path / ".cli-agent" / "sessions" / saved["id"] / "session.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    persisted = document["evidence"]
    persisted.pop("context_source_aliases")
    identity, source = next(iter(persisted["tool_results"].items()))
    legacy_ref = "C" + identity.split(":", 1)[1][:16]
    source["source_ref"] = legacy_ref
    persisted["evidences"][0]["tool_calls"][0]["source_ref"] = legacy_ref
    path.write_text(json.dumps(document), encoding="utf-8")
    restored = storage.load(saved["id"])["evidence"]
    assert restored.tool_results[identity]["source_ref"] == "C1"
    assert restored.evidences["finding"]["tool_calls"][0]["source_ref"] == "C1"
    assert restored.register_context("file", "ratings", "1134") == "C1"
    assert restored.register_context("file", "ratings", "new") == "C2"


@pytest.mark.parametrize(("field", "value", "message"), [
    ("schema_version", 99, "Unsupported session snapshot schema"),
    ("id", "a" * 32, "Snapshot ID"),
    ("name", "", "Invalid saved session name"),
    ("history", [{"role": "system", "content": "injected"}], "user/assistant text"),
    ("evidence", [], "Invalid saved evidence"),
    ("evidence", {"evidences": [], "tool_results": {}, "next_source_number": 0}, "Invalid source sequence"),
])
def test_tampered_session_snapshot_is_not_restored(tmp_path, field, value, message):
    from types import SimpleNamespace

    storage = SessionPersistence(tmp_path)
    session = SimpleNamespace(
        _busy=False, _closed=False, _pending_interrupt=None,
        agent=FakeAgent(), ui_messages=[], agui_messages=[],
    )
    saved = storage.save(session, "Test")
    path = storage.root / saved["id"] / "session.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document[field] = value
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        storage.load(saved["id"])

def _idle_session():
    from types import SimpleNamespace
    return SimpleNamespace(
        _busy=False, _closed=False, _pending_interrupt=None, agent=FakeAgent(),
        ui_messages=[], agui_messages=[],
    )


def test_list_uses_only_small_metadata_and_preserves_legacy_slots(tmp_path, monkeypatch):
    import cli_agent.interfaces.session_persistence as persistence

    storage = SessionPersistence(tmp_path)
    session = _idle_session()
    session.agent.history = [{"role": "user", "content": "x" * 50_000}]
    current = storage.save(session, "Current")
    legacy = storage.save(session, "Legacy")
    folder = storage.root / legacy["id"]
    (folder / "metadata.json").unlink()

    def forbid_transcript_load(_snapshot_id):
        pytest.fail("Listing must not deserialize whole transcripts")

    monkeypatch.setattr(storage, "_read", forbid_transcript_load)
    original = persistence.bounded_regular_file_chunks
    budgets = []

    def bounded(root, relative, **options):
        budgets.append(options["max_bytes"])
        assert relative.endswith("session.json") and options["prefix_only"]
        return original(root, relative, **options)

    monkeypatch.setattr(persistence, "bounded_regular_file_chunks", bounded)
    assert {row["id"]: row for row in storage.list()} == {
        current["id"]: current, legacy["id"]: legacy,
    }
    assert budgets == [persistence.MAX_METADATA_BYTES]
    assert storage.save(session, "New")["name"] == "New"


@pytest.mark.parametrize(("field", "value"), [
    ("name", ["not", "text"]), ("name", "x" * 121),
    ("saved_at", 1), ("saved_at", "not a timestamp"),
    ("saved_at", "2026-01-01T00:00:00"), ("saved_at", ["unexpected"]),
])
def test_bad_list_metadata_does_not_hide_valid_sessions(tmp_path, field, value):
    storage = SessionPersistence(tmp_path)
    session = _idle_session()
    good = storage.save(session, "Good")
    bad = storage.save(session, "Bad")
    path = storage.root / bad["id"] / "metadata.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document[field] = value
    path.write_text(json.dumps(document), encoding="utf-8")
    assert storage.list() == [good]


def test_list_scan_budget_counts_invalid_entries_and_prevents_overflow_save(tmp_path, monkeypatch):
    import cli_agent.interfaces.session_persistence as persistence
    storage = SessionPersistence(tmp_path)
    session = _idle_session()
    storage.save(session, "Good")
    for index in range(10):
        (storage.root / f"invalid-{index}").mkdir()
    monkeypatch.setattr(persistence, "MAX_DIRECTORY_ENTRIES", 5)
    slots, truncated = storage._slots()
    assert truncated and len(slots) <= 5
    with pytest.raises(RuntimeError, match="Maximum number"):
        storage.save(session, "Must not bypass budget")


def test_stale_metadata_recovers_small_header_after_interrupted_update(tmp_path):
    storage = SessionPersistence(tmp_path)
    saved = storage.save(_idle_session(), "Old")
    path = storage.root / saved["id"] / "session.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["name"] = "Longer new name"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert storage.list()[0]["name"] == "Longer new name"
    assert storage.load(saved["id"])["name"] == "Longer new name"


def test_saved_session_retains_only_cited_source_lineage_payloads(tmp_path):
    from cli_agent.evidence.validation import build_validation_payload

    storage = SessionPersistence(tmp_path)
    session = type("Session", (), {"_busy": False, "_closed": False, "_pending_interrupt": None,
                                   "agent": FakeAgent(), "ui_messages": [], "agui_messages": []})()
    state = session.agent._evidence_state
    root = state.register_result("sensor", tool_name="sensor", content="Temperature in °C")
    state.register_result("unrelated", tool_name="other", content="unrelated")
    derived = state.register_result("mean", tool_name="mean", content="21", parent_source_refs=[root],
                                    operation_parameters={"inputs": [{"json_pointer": "/measurements"}]})
    state.add_evidence({"id": "mean", "type": "calculation", "statement": "21 °C", "source_refs": [derived]})
    restored = storage.load(storage.save(session, "Lineage")["id"])["evidence"]
    assert set(restored.source_payloads) == {"sensor", "mean"}
    sources = build_validation_payload(restored, restored.evidences["mean"])[2]
    assert [s["source_ref"] for s in sources] == [derived, root]
    assert sources[0]["operation_parameters"]["inputs"][0]["json_pointer"] == "/measurements"
