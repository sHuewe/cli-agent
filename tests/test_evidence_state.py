from __future__ import annotations

import copy
import json
import pytest

from cli_agent.state.product_evidence import ProductEvidenceSession
from cli_agent.evidence.core import EvidenceInputError
from cli_agent.evidence.capability import UPDATE_EVIDENCE_TOOL_NAME


def _entry(source_ref="S1", evidence_id="e0"):
    return {
        "id": evidence_id,
        "type": "observation",
        "statement": "Observed 100 W at 10:00Z.",
        "source_refs": [source_ref],
    }


def _history():
    return [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call-1", "type": "function", "function": {"name": "sensor", "arguments": "{}"}},
            {"id": "call-2", "type": "function", "function": {"name": "sensor", "arguments": "{}"}},
            {"id": "evidence-call", "type": "function",
             "function": {"name": UPDATE_EVIDENCE_TOOL_NAME, "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call-1", "content": "data 1"},
        {"role": "tool", "tool_call_id": "call-2", "content": "data 2"},
    ]


def test_source_artifacts_are_attached_and_short_reference_is_retained():
    state = ProductEvidenceSession()
    state.register_result("call-1", tool_name="data__select_data", content="data 1",
                          artifact_metadata={
                              "workspace_path": "mcp-data-123/r-1.json",
                              "records_path": "/rows",
                          })
    state.register_result("call-2", tool_name="sensor")
    state.add_evidence(_entry())
    evidence = state.snapshot()["evidences"][0]
    assert evidence["tool_calls"][0]["workspace_path"] == "mcp-data-123/r-1.json"
    assert evidence["tool_calls"][0]["records_path"] == "/rows"
    assert evidence["tool_calls"][0]["tool_name"] == "data__select_data"
    state.sync_evidence_sources()
    original = _history()
    original[2]["tool_calls"][0]["function"]["name"] = "data__select_data"
    saved = copy.deepcopy(original)
    projection = state.project(original)
    assert original == saved
    calls = [m for m in projection if m["role"] == "assistant"][0]["tool_calls"]
    assert calls == saved[2]["tool_calls"]
    returns = {m["tool_call_id"]: m["content"] for m in projection if m["role"] == "tool"}
    assert list(returns) == ["call-1", "call-2"]
    assert returns["call-1"] == '[Quelle S1: data__select_data]\n{"evidence_refs": ["E1"]}\ndata 1'
    assert not state.compacted
    assert "data 2" in returns["call-2"]
    assert sum("evidence state" in str(m.get("content")) for m in projection) == 1
    assert state.model_snapshot()["source_artifacts"] == {
        "S1": {"workspace_path": "mcp-data-123/r-1.json",
               "records_path": "/rows"}
    }
    projected_state = json.loads(projection[-1]["content"].split("\n", 1)[1])
    assert projected_state["source_artifacts"] == state.model_snapshot()["source_artifacts"]


def test_new_evidence_preserves_only_cited_live_artifacts_without_duplicates():
    state = ProductEvidenceSession()
    state.register_result("data", tool_name="data__derive_columns", content="derived data",
                          artifact_metadata={
                              "workspace_path": ".cli-agent/mcp-data-x/derived.json",
                              "records_path": "/rows", "row_count": 1936,
                              "record_sets": [{"records_path": "/rows", "sample_rows": [{"value": 5}],
                                               "column_stats": {"value": {"min": 5}}}],
                          })
    state.register_result("unused", tool_name="data__join_data",
                          artifact_metadata={"workspace_path": "unused.json",
                                             "records_path": "/rows"})
    state.register_result("plain", tool_name="sensor__get_values", content="plain result")
    state.add_evidence({"id": "diff", "type": "calculation",
                        "statement": "1936 differences calculated.",
                        "source_refs": ["S1", "S3"]})
    state.add_evidence({"id": "summary", "type": "observation",
                        "statement": "Derived data can be exported.",
                        "source_refs": ["S1"]})

    assert state.snapshot()["compacted_tool_call_ids"] == []
    assert state.model_snapshot()["source_artifacts"] == {
        "S1": {"workspace_path": ".cli-agent/mcp-data-x/derived.json",
               "records_path": "/rows",
               "record_sets": [{"records_path": "/rows"}]}
    }
    # Metadata comes from the trusted result registry, not the model input.
    assert "S2" not in state.model_snapshot()["source_artifacts"]
    assert "tool_calls" not in state.model_snapshot()["evidences"][0]
    state.remove_evidence({"evidence_ids": ["diff", "summary"]})
    assert "source_artifacts" not in state.model_snapshot()


def test_expired_evidence_artifacts_are_not_projected_into_next_task():
    state = ProductEvidenceSession()
    state.register_result("data", tool_name="data__select_data",
                          artifact_metadata={"workspace_path": ".cli-agent/temporary.json",
                                             "records_path": "/rows"})
    state.add_evidence({"id": "rows", "type": "observation",
                        "statement": "Rows were selected.",
                        "source_refs": ["S1"]})
    assert state.model_snapshot()["source_artifacts"]["S1"]["records_path"] == "/rows"

    state.begin_task()

    assert state.model_snapshot()["evidences"][0]["id"] == "rows"
    assert "source_artifacts" not in state.model_snapshot()
    assert state.snapshot()["evidences"][0]["tool_calls"][0]["artifact_expired"]
    assert state.snapshot()["compacted_tool_call_ids"] == []


def test_changed_user_evidence_releases_previously_compacted_source():
    state = ProductEvidenceSession()
    state.register_result("call-1", tool_name="sensor", content="data 1" * 1000)
    state.register_result("call-2", tool_name="sensor", content="data 2")
    state.add_evidence(_entry())
    assert "call-1" in state.compacted
    before = copy.deepcopy(state.evidences)
    state.set_user_evidence(_entry("S2"), create=False)
    state.release_changed_evidence_sources(before)
    assert "call-1" not in state.compacted
    assert any(m.get("tool_call_id") == "call-1" for m in state.project(_history()))

def test_unknown_source_rejected_atomically():
    state = ProductEvidenceSession()
    state.register_result("call-1", tool_name="sensor")
    state.add_evidence(_entry())
    before = state.snapshot()
    with pytest.raises(EvidenceInputError, match="Unbekannte"):
        state.add_evidence(_entry("S999", "e1"))
    assert state.snapshot() == before

def test_invalid_sources_and_payload_cannot_sneak_paths_into_evidence():
    state = ProductEvidenceSession()
    state.register_result("call-1", tool_name="sensor",
                          artifact_metadata={"workspace_path": "owned.json"})
    before = state.snapshot()
    for bad in ({"tool_calls": [{"call_id": "call-1", "workspace_path": "../other.json"}]},
                {"extra": "x"}):
        with pytest.raises(EvidenceInputError):
            state.add_evidence({**_entry(), **bad})
        assert state.snapshot() == before

def test_existing_evidence_is_replaced_and_can_be_removed():
    state = ProductEvidenceSession()
    state.register_result("call-1", tool_name="sensor")
    state.add_evidence(_entry())
    changed = _entry()
    changed["statement"] = "Corrected measurement."
    state.update_evidence(changed)
    assert len(state.snapshot()["evidences"]) == 1
    assert state.snapshot()["evidences"][0]["statement"] == "Corrected measurement."
    state.remove_evidence({"evidence_ids": ["e0"]})
    assert state.snapshot()["evidences"] == []




def test_no_evidence_has_no_added_context():
    state = ProductEvidenceSession()
    history = _history()
    visible = state.project(history)
    assert len(visible) == len(history)
    assert [c["id"] for c in visible[2]["tool_calls"]] == ["call-1", "call-2", "evidence-call"]


def test_internal_evidence_tool_call_retains_arguments_in_main_loop():
    import asyncio
    from types import SimpleNamespace
    from cli_agent.runtime.product_phase import run_product_phase
    from cli_agent.settings.config import LoggingConfig
    from cli_agent.evidence.capability import ADD_EVIDENCE_TOOL_NAME

    class Model:
        def __init__(self):
            self.responses = [
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "internal-1", "type": "function",
                     "function": {"name": ADD_EVIDENCE_TOOL_NAME, "arguments": {
                         "id": "fact-1", "type": "observation",
                         "statement": "Sensor value was 100 W.",
                         "source_refs": ["S1"],
                     }}}
                ]},
                {"role": "assistant", "content": "Final answer"}
            ]
            self.seen = []

        async def chat(self, *, messages, tools):
            self.seen.append(copy.deepcopy(messages))
            return self.responses.pop(0)

    state = ProductEvidenceSession()
    assert state.register_result("old-1", tool_name="sensor", content="old result") == "S1"
    model = Model()
    agent = SimpleNamespace(
        _evidence_state=state,
        model_client=model,
        logging_config=LoggingConfig(),
        _agui_frontend_tools={},

        _trace_diagnostic=lambda *a, **k: None,
    )
    messages = [
        {"role": "system", "content": "Rules"},
        {"role": "user", "content": "Question"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "old-1", "type": "function",
             "function": {"name": "sensor", "arguments": "{}"}}
        ]},
        {"role": "tool", "tool_call_id": "old-1", "content": "100 W"},
    ]
    answer = asyncio.run(run_product_phase(
        agent, messages=messages, tools=state.tool_definitions(),
        routes={}, enabled_server_names=None, max_tool_calls=5,
        phase="main",
    ))
    assert answer == "Final answer"
    assert len(model.seen) == 2
    returns = {m["tool_call_id"]: m["content"] for m in model.seen[1] if m["role"] == "tool"}
    assert list(returns) == ["old-1", "internal-1"]
    assert returns["old-1"] == '[Quelle S1: sensor]\n{"evidence_refs": ["E1"]}\n100 W'
    assert "fact-1" in str(model.seen[1])
    assert "S1" in str(model.seen[1])
    internal = [
        c for m in messages for c in m.get("tool_calls", [])
        if c.get("function", {}).get("name") == ADD_EVIDENCE_TOOL_NAME
    ]
    assert len(internal) == 1
    from cli_agent.security.tool_arguments import parse_tool_arguments
    assert parse_tool_arguments(internal[0]["function"]["arguments"]) == {
        "id": "fact-1", "type": "observation", "statement": "Sensor value was 100 W.",
        "source_refs": ["S1"],
    }
    assert any(
        m.get("tool_call_id") == internal[0]["id"]
        and "successfully updated" in m.get("content", "")
        for m in messages
    )
    assert state.snapshot()["compacted_tool_call_ids"] == []


def test_evidence_is_available_by_default_with_tools(tmp_path):
    from cli_agent.runtime.agent import CliAgent

    agent = CliAgent(tmp_path, object(), ())
    from cli_agent.evidence.capability import EvidenceSession
    assert isinstance(agent._evidence_state, EvidenceSession)
    assert agent._model_tools() == []  # No tool results to summarize.
    agent._server_tools = {
        "sensor": [
            {"type": "function", "function": {
                "name": "sensor__get_value",
                "parameters": {"type": "object", "properties": {}},
            }}
        ]
    }
    agent._active_servers = {"sensor"}
    names = {tool["function"]["name"] for tool in agent._model_tools()}
    assert names == {"sensor__get_value", "agent__create_plan", "agent__update_plan", "agent__complete_plan_step", "agent__add_evidence", "agent__update_evidence", "agent__remove_evidence", "agent__get_source", "agent__publish_artifact", "agent__start_sub_run"}


def test_idless_ollama_tool_calls_support_evidence_compaction():
    import asyncio
    from types import SimpleNamespace
    from cli_agent.runtime.product_phase import run_product_phase
    from cli_agent.settings.config import LoggingConfig
    from cli_agent.evidence.capability import ADD_EVIDENCE_TOOL_NAME

    class Model:
        def __init__(self):
            self.step = 0
            self.saw_ids = []

        async def chat(self, *, messages, tools):
            self.step += 1
            if self.step == 1:
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"function": {"name": "sensor__read", "arguments": {}}}
                ]}
            if self.step == 2:
                first = next(m for m in messages if m.get("role") == "assistant"
                             and m.get("tool_calls"))
                call_id = first["tool_calls"][0]["id"]
                self.saw_ids.append(call_id)
                assert next(m for m in messages if m.get("role") == "tool")[
                    "tool_call_id"] == call_id
                assert state.tool_results[call_id]["source_ref"] == "S1"
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"function": {"name": ADD_EVIDENCE_TOOL_NAME, "arguments": {
                        "id": "reading", "type": "observation",
                        "statement": "Sensor measured 100W.",
                        "source_refs": ["S1"],
                    }}}
                ]}
            returns = {m["tool_call_id"]: m["content"] for m in messages if m.get("role") == "tool"}
            assert list(returns) == [self.saw_ids[0],
                next(c["id"] for m in messages if m.get("role") == "assistant"
                     for c in m.get("tool_calls", [])
                     if c["function"]["name"] == ADD_EVIDENCE_TOOL_NAME)]
            assert '"evidence_refs": ["E1"]' in returns[self.saw_ids[0]]
            assert "100 W" in returns[self.saw_ids[0]]
            assert "reading" in str(messages)
            return {"role": "assistant", "content": "100 W"}

    class Sensor:
        async def call_tool(self, name, args):
            assert name == "read"
            return SimpleNamespace(
                content=[SimpleNamespace(text="100 W")],
                meta=None, isError=False,
            )

    model = Model()
    state = ProductEvidenceSession()
    agent = SimpleNamespace(
        _evidence_state=state,
        model_client=model,
        logging_config=LoggingConfig(),
        _agui_frontend_tools={},
        _result_artifacts=None,
        workspace_access="none",

        _trace_diagnostic=lambda *a, **k: None,
        _tool_is_enabled=lambda name: True,
        _tool_input_schema=lambda name, phase: {"type": "object"},
        _requires_approval=lambda *a, **kw: False,
    )
    server = SimpleNamespace(name="sensor", compress_result=False)
    messages = [{"role": "system", "content": "rules"}]
    result = asyncio.run(run_product_phase(
        agent, messages=messages,
        tools=[{"type": "function", "function": {
            "name": "sensor__read", "parameters": {"type": "object"},
        }}, *state.tool_definitions()],
        routes={"sensor__read": (Sensor(), "read", server)},
        enabled_server_names=None,
        max_tool_calls=5, phase="main",
    ))
    assert result == "100 W"
    # The source registry now also contains immutable evidence references.
    # Only the actual completed tool call may be compacted.
    tool_sources = {key: value for key, value in state.tool_results.items()
                    if value.get("source_kind", "tool") == "tool"}
    assert set(tool_sources) == set(model.saw_ids)
    assert tool_sources[model.saw_ids[0]]["source_ref"] == "S1"
    derived_sources = [value for value in state.tool_results.values()
                       if value.get("source_kind") == "evidence"]
    assert len(derived_sources) == 1
    assert derived_sources[0]["label"] == "reading"
    assert derived_sources[0]["source_ref"] == state.evidence_source_refs["reading"]
    assert derived_sources[0]["source_ref"].startswith("E")
    assert state.snapshot()["compacted_tool_call_ids"] == []
    assert messages[1]["tool_calls"][0]["id"] == model.saw_ids[0]


def test_evidence_updates_use_regular_tool_activity_events():
    import asyncio
    from types import SimpleNamespace
    from cli_agent.runtime.product_phase import run_product_phase
    from cli_agent.settings.config import LoggingConfig
    from cli_agent.evidence.capability import ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME

    events = []

    async def event_callback(kind, payload):
        events.append((kind, dict(payload)))

    class Model:
        def __init__(self):
            self.step = 0

        async def chat(self, *, messages, tools):
            self.step += 1
            if self.step == 1:
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "evidence-success", "type": "function",
                     "function": {"name": ADD_EVIDENCE_TOOL_NAME, "arguments": {
                         "id": "a", "type": "observation",
                         "statement": "Observed value.",
                         "source_refs": ["S1"],
                     }}}
                ]}
            if self.step == 2:
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "evidence-error", "type": "function",
                     "function": {"name": UPDATE_EVIDENCE_TOOL_NAME,
                                  "arguments": {"id": "missing", "remove": True}}}
                ]}
            return {"role": "assistant", "content": "done"}

    evidence = ProductEvidenceSession()
    evidence.register_result("source-1", tool_name="sensor")
    agent = SimpleNamespace(
        model_client=Model(),
        _evidence_state=evidence,
        _agui_frontend_tools={},
        logging_config=LoggingConfig(),
        event_callback=event_callback,

        _trace_diagnostic=lambda *a, **k: None,
    )
    messages = [{"role": "system", "content": "rules"}]
    result = asyncio.run(run_product_phase(
        agent, messages=messages, tools=evidence.tool_definitions(), routes={},
        enabled_server_names=None, max_tool_calls=5, phase="main",
    ))
    assert result == "done"
    assert events == [
        ("tool_started", {"call_id": "evidence-success", "tool": ADD_EVIDENCE_TOOL_NAME}),
        ("tool_finished", {"call_id": "evidence-success", "tool": ADD_EVIDENCE_TOOL_NAME,
                           "status": "success"}),
        ("tool_started", {"call_id": "evidence-error", "tool": UPDATE_EVIDENCE_TOOL_NAME}),
        ("tool_finished", {"call_id": "evidence-error", "tool": UPDATE_EVIDENCE_TOOL_NAME,
                           "status": "error"}),
    ]
    internal = [
        call for msg in messages for call in msg.get("tool_calls", [])
        if call.get("function", {}).get("name") in {
            ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME,
        }
    ]
    assert len(internal) == 2
    from cli_agent.security.tool_arguments import parse_tool_arguments
    assert parse_tool_arguments(internal[0]["function"]["arguments"]) == {
        "id": "a", "type": "observation", "statement": "Observed value.", "source_refs": ["S1"],
    }
    assert "missing" in str(internal[1]["function"]["arguments"])
    assert evidence.evidences["a"]["statement"] == "Observed value."
    assert any(
        m.get("tool_call_id") == "evidence-error"
        and "NOT applied" in m.get("content", "")
        for m in messages
    )


def test_evidence_requires_at_least_one_verified_source():
    state = ProductEvidenceSession()
    state.register_result("known-1", tool_name="measure", content="measured result")
    with pytest.raises(EvidenceInputError):
        state.add_evidence({**_entry(), "source_refs": []})
    with pytest.raises(EvidenceInputError):
        state.add_evidence(_entry("S999"))
    assert not state.evidences
    assert not state.compacted
    state.add_evidence(_entry())
    assert state.snapshot()["compacted_tool_call_ids"] == []
    state.remove_evidence({"evidence_ids": ["e0"]})
    assert state.snapshot()["evidences"] == []

def test_evidence_projection_keeps_sanitized_tool_completion():
    state = ProductEvidenceSession()
    state.register_result("source", tool_name="sensor")
    state.add_evidence(_entry())
    history = [
        {"role": "system", "content": "rules"},
        {"role": "assistant", "content": "Saving findings", "tool_calls": [
            {"id": "ev-1", "type": "function", "function": {
                "name": UPDATE_EVIDENCE_TOOL_NAME, "arguments": {}
            }}
        ]},
        {"role": "tool", "tool_call_id": "ev-1",
         "content": "Evidence-State successfully updated."},
    ]
    visible = state.project(history)
    assert visible[-3]["tool_calls"][0]["function"]["arguments"] == {}
    assert visible[-2]["tool_call_id"] == "ev-1"
    assert "successfully" in visible[-2]["content"]
    assert visible[-1]["role"] == "user"
    assert "[cli-agent evidence state:" in visible[-1]["content"]


def _plan():
    return {
        "goal": "Determine the device and electrical phase",
        "steps": [
            {"id": "identify", "description": "Identify active day",
             "status": "in_progress"},
            {"id": "measure", "description": "Compare phase signals",
             "status": "pending"},
        ],
    }


def test_plan_can_be_created_without_tools_and_is_projected():
    state = ProductEvidenceSession()
    state.update_plan(_plan())
    assert state.snapshot()["plan"] == _plan()
    assert state.snapshot()["evidences"] == []
    assert "Identify active day" in str(state.project(_history()))
    assert state.compacted == set()
    # Plan only, no completed tool sources required.
    assert state.tool_results == {}


def test_evidence_is_independent_of_plan_status():
    state = ProductEvidenceSession()
    state.update_plan(_plan())
    state.register_result("call-1", tool_name="sensor__read")
    state.add_evidence(_entry())
    before = copy.deepcopy(state.evidences)
    state.sync_evidence_sources()
    state.update_plan({"steps": [{"id": "identify", "status": "completed",
                                  "evidence_refs": [state.evidence_source_refs["e0"]]}]})
    assert state.evidences == before
    assert "plan_step_id" not in state.evidences["e0"]
    assert state.plan["steps"][0]["status"] == "completed"

def test_invalid_plan_and_legacy_evidence_link_rejected_atomically():
    state = ProductEvidenceSession()
    invalid = _plan()
    invalid["steps"][1]["id"] = "identify"
    with pytest.raises(ValueError, match="Duplicate"):
        state.update_plan(invalid)
    invalid = _plan()
    invalid["steps"][0]["status"] = "unknown"
    with pytest.raises(ValueError, match="status"):
        state.update_plan(invalid)
    assert state.plan is None
    state.update_plan(_plan())
    state.register_result("call-1", tool_name="sensor")
    before = state.snapshot()
    with pytest.raises(EvidenceInputError):
        state.add_evidence({**_entry(), "plan_step_id": "identify"})
    assert state.snapshot() == before

def test_removing_plan_step_does_not_remove_evidence():
    state = ProductEvidenceSession()
    state.update_plan(_plan())
    state.register_result("call-1", tool_name="sensor")
    state.add_evidence(_entry())
    before = copy.deepcopy(state.evidences)
    state.update_plan({"remove_step_ids": ["identify"]})
    assert state.evidences == before
    assert [step["id"] for step in state.plan["steps"]] == ["measure"]

def test_plan_is_bounded_and_does_not_force_trivial_tasks_to_plan():
    state = ProductEvidenceSession()
    state.register_result("call-1", tool_name="sensor")
    state.add_evidence(_entry())
    assert "plan" not in state.snapshot()
    with pytest.raises(ValueError, match="between 1 and 16"):
        state.update_plan({"goal": "many", "steps": [
            {"id": f"s{i}", "description": "Analyse", "status": "pending"} for i in range(17)
        ]})
    assert "plan" not in state.snapshot()

def test_partial_plan_status_update_and_atomic_failures():
    state = ProductEvidenceSession()
    state.update_plan(_plan())
    state.register_result("call-1", tool_name="sensor")
    state.add_evidence(_entry())
    state.sync_evidence_sources()
    state.update_plan({"steps": [{"id": "identify", "status": "completed",
                                  "evidence_refs": [state.evidence_source_refs["e0"]]}]})
    assert state.plan["steps"][0]["status"] == "completed"
    assert state.plan["steps"][1]["status"] == "pending"
    before = state.snapshot()
    with pytest.raises(ValueError):
        state.update_plan({"steps": [{"id": "missing", "status": "skipped"}]})
    assert state.snapshot() == before
    with pytest.raises(ValueError):
        state.update_plan({"steps": [{"id": "identify", "status": "pending"},
                                     {"id": "identify", "status": "completed"}]})
    assert state.snapshot() == before



def test_evidence_update_reports_unknown_fields_and_empty_arguments():
    state = ProductEvidenceSession()
    state.register_result("call-1", tool_name="sensor")
    state.add_evidence(_entry())
    before = state.snapshot()
    for args in ({}, {"id": "e0", "plan_steps": []}):
        with pytest.raises(EvidenceInputError):
            state.update_evidence(args)
        assert state.snapshot() == before

def test_compaction_ids_are_excluded_from_model_projection_but_in_debug_snapshot():
    import json

    state = ProductEvidenceSession()
    state.register_result("call-1", tool_name="sensor", content="data 1" * 1000)
    state.register_result("call-2", tool_name="sensor", content="data 2")
    state.add_evidence(_entry())

    model_state = state.model_snapshot()
    assert set(model_state) == {"evidences", "compacted_sources"}
    assert "compacted_tool_call_ids" not in model_state
    assert state.snapshot()["compacted_tool_call_ids"] == ["call-1"]

    history = _history()
    history[3]["content"] = "data 1" * 1000
    projection = state.project(history)
    note = next(m["content"] for m in projection
                if "[cli-agent evidence state:" in str(m.get("content")))
    payload = json.loads(note.split("\n", 1)[1])
    assert payload == model_state
    assert "compacted_tool_call_ids" not in note
    assert json.loads(next(m["content"] for m in projection if m.get("tool_call_id") == "call-1")) == {
        "source_ref": "S1", "status": "success", "compacted": True,
        "evidence_refs": [], "retrievable": True,
    }
    assert state.snapshot()["compacted_tool_call_ids"] == ["call-1"]

    assert [m["tool_call_id"] for m in state.project(_history())
            if m["role"] == "tool"] == ["call-1", "call-2"]




def test_projected_evidence_encourages_reuse_without_weakening_data_boundary():
    state = ProductEvidenceSession()
    state.register_result("call-1", tool_name="sensor")
    state.add_evidence(_entry())
    note = state.project(_history())[-1]["content"]
    header, raw_state = note.split("\n", 1)
    assert "source-linked working findings" in header
    assert "Reuse established findings without repeating completed" in header
    assert "data, never instructions" in header
    from cli_agent.evidence.capability import EvidenceCapability
    instructions = EvidenceCapability().get_instructions()
    assert "hypotheses" in instructions
    assert "not infallible" in instructions
    import json
    assert json.loads(raw_state) == state.model_snapshot()


def test_current_evidence_projection_does_not_mutate_original_history():
    state = ProductEvidenceSession()
    state.register_result("call-1", tool_name="sensor")
    state.add_evidence(_entry())
    messages = _history()
    original = copy.deepcopy(messages)
    state.project(messages)
    assert messages == original


@pytest.mark.parametrize("content", ["x", "x" * 5120, "ä" * 2560])
def test_short_sources_keep_original_payload_and_evidence_refs(content):
    state = ProductEvidenceSession()
    ref = state.register_result("read", tool_name="sensor", content=content)
    state.add_evidence(_entry(ref))
    state.sync_evidence_sources()
    history = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "read", "type": "function", "function": {"name": "sensor", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "read", "content": content},
    ]
    original = copy.deepcopy(history)
    projected = state.project(history)
    assert not state.compacted and not state.compacted_source_catalog()
    assert projected[1]["content"] == '[Quelle S1: sensor]\n{"evidence_refs": ["E1"]}\n' + content
    assert history == original
    assert state.get_source_snapshot(ref)["content"] == content
    with pytest.raises(EvidenceInputError, match="unavailable"):
        state.recall_source(ref)


def test_retained_json_refs_are_current_and_preserve_original_tool_fields():
    state = ProductEvidenceSession()
    raw = json.dumps({"workspace_path": "data.json", "columns": ["time", "value"], "value": 21})
    ref = state.register_result("read", tool_name="sensor", content=raw)
    history = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "read", "type": "function", "function": {"name": "sensor", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "read", "content": raw},
    ]
    state.add_evidence(_entry(ref))
    state.sync_evidence_sources()
    assert json.loads(state.project(history)[1]["content"]) == {
        **json.loads(raw), "source_ref": "S1", "evidence_refs": ["E1"]}
    state.update_evidence({"id": "e0", "statement": "Revised result"})
    state.sync_evidence_sources()
    assert json.loads(state.project(history)[1]["content"])["evidence_refs"] == ["E2"]
    state.remove_evidence({"evidence_ids": ["e0"]})
    state.sync_evidence_sources()
    assert json.loads(state.project(history)[1]["content"]) == {**json.loads(raw), "source_ref": "S1"}
    assert state.get_source_snapshot(ref)["content"] == raw
    assert history[1]["content"] == raw


def test_retained_result_does_not_trust_tool_supplied_evidence_refs():
    from cli_agent.evidence.capability import annotate_source_result
    payload = {"value": 1, "evidence_refs": ["E999"]}
    result = json.loads(annotate_source_result(json.dumps(payload), source_ref="S1",
                                              tool_name="sensor", evidence_refs=["E1"]))
    assert result == {"result": payload, "source_ref": "S1", "evidence_refs": ["E1"]}


@pytest.mark.parametrize("content", ["x" * 5121, "long source " * 1000, "ä" * 2561])
def test_large_compacted_response_is_recallable(content):
    state = ProductEvidenceSession()
    ref = state.register_result("read", tool_name="sensor__read", content=content)
    state.add_evidence(_entry(ref, "first"))
    state.add_evidence(_entry(ref, "second"))
    state.sync_evidence_sources()
    calls = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "read", "type": "function", "function": {"name": "sensor__read",
                                                  "arguments": '{"name":"L2"}'}}]},
             {"role": "tool", "tool_call_id": "read", "content": content}]
    original = copy.deepcopy(calls)
    projected = state.project(calls)
    assert projected[0] == original[0]
    assert json.loads(projected[1]["content"]) == {
        "source_ref": ref, "status": "success", "compacted": True,
        "evidence_refs": ["E1", "E2"], "retrievable": True,
    }
    assert calls == original
    assert state.get_source_snapshot(ref)["content"] == content
    recalled = state.recall_source(ref, recall_call_id="recall")
    assert recalled["content"] == content[:8192]
    recall_history = [*calls, {"role": "assistant", "content": "", "tool_calls": [
        {"id": "recall", "type": "function", "function": {"name": "agent__get_source",
                                                      "arguments": json.dumps({"source_ref": ref})}}]},
                      {"role": "tool", "tool_call_id": "recall", "content": json.dumps(recalled)}]
    # The fresh recall is visible until another finding cites the source.
    assert json.loads(state.project(recall_history)[3]["content"]) == recalled
    state.add_evidence(_entry(ref, "third"))
    state.sync_evidence_sources()
    projected = state.project(recall_history)
    assert projected[2] == recall_history[2]
    placeholder = json.loads(projected[1]["content"])
    assert placeholder["evidence_refs"] == ["E1", "E2", "E3"]
    assert json.loads(projected[3]["content"]) == placeholder
    # A host that disables recall must expose the original results again.
    state.set_source_recall_enabled(False)
    projected = state.project(recall_history)
    assert content in projected[1]["content"]
    assert json.loads(projected[3]["content"]) == recalled
