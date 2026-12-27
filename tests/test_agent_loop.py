from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from cli_agent.context.agent_knowledge import _KnowledgeRunState
from cli_agent.runtime.product_phase import run_product_phase
from cli_agent.settings.config import LoggingConfig


class SequenceModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.tool_sets = []

    async def chat(self, *, messages, tools):
        self.tool_sets.append(list(tools))
        return self.responses.pop(0)


class LoopAgent:
    def __init__(self, responses):
        self.model_client = SequenceModel(responses)
        self.logging_config = LoggingConfig()
        self.dumps = []
        self.discarded = []


    def _trace_diagnostic(self, filename, value):
        self.dumps.append((filename, value))

    def _discard_rejected_tool_call(self, messages, assistant_message, tool_call, tool_message):
        self.discarded.append((assistant_message, tool_call, tool_message))

    def _append_tool_error(self, messages, tool_call, exposed_name, error):
        message = {
            "role": "tool",
            "tool_call_id": tool_call.get("id"),
            "name": exposed_name,
            "content": error,
        }
        messages.append(message)
        return message

    def _tool_input_schema(self, exposed_name, *, phase):
        del exposed_name, phase
        return {"type": "object"}


def _run(agent, *, phase="main", state=None, tools=None, routes=None, max_concept_reads=10):
    return asyncio.run(
        run_product_phase(
            agent,
            messages=[{"role": "system", "content": "system"}],
            tools=tools or [],
            routes=routes or {},
            enabled_server_names=None,
            max_tool_calls=10,
            phase=phase,
            knowledge_state=state,
            max_concept_reads=max_concept_reads,
        )
    )


def test_main_loop_retries_one_empty_response_then_returns_answer() -> None:
    agent = LoopAgent(
        [
            {"role": "assistant", "content": ""},
            {"role": "assistant", "content": "answer"},
        ]
    )
    assert _run(agent) == "answer"
    assert len(agent.model_client.tool_sets) == 2


def test_main_loop_returns_placeholder_after_two_empty_responses() -> None:
    agent = LoopAgent(
        [
            {"role": "assistant", "content": ""},
            {"role": "assistant", "content": ""},
        ]
    )
    assert _run(agent) == "(The model did not produce an answer.)"


def test_knowledge_loop_retries_invalid_selection_then_accepts_correction() -> None:
    state = _KnowledgeRunState()
    token = state.register_concept(
        {"kind": "concept", "path": "a.md", "content": "A"}
    )
    assert token is not None
    agent = LoopAgent(
        [
            {
                "role": "assistant",
                "content": json.dumps(
                    {"found_content": True, "selected_okf_tokens": ["bad"]}
                ),
            },
            {
                "role": "assistant",
                "content": json.dumps(
                    {"found_content": True, "selected_okf_tokens": [token]}
                ),
            },
        ]
    )
    tools = [{"type": "function", "function": {"name": "okf__knowledge_read", "description": None, "parameters": {}}}]
    result = json.loads(_run(agent, phase="knowledge", state=state, tools=tools))
    assert result["selected_okf_tokens"] == [token]
    assert agent.model_client.tool_sets[0] == tools
    assert agent.model_client.tool_sets[1] == []


def test_knowledge_loop_falls_back_after_repeated_invalid_selections() -> None:
    state = _KnowledgeRunState()
    token = state.register_concept(
        {"kind": "concept", "path": "a.md", "content": "A"}
    )
    assert token is not None
    invalid = {
        "role": "assistant",
        "content": json.dumps(
            {"found_content": True, "selected_okf_tokens": ["bad"]}
        ),
    }
    agent = LoopAgent([invalid.copy(), invalid.copy(), invalid.copy()])
    result = json.loads(_run(agent, phase="knowledge", state=state))
    assert result["found_content"] is True
    assert result["selected_okf_tokens"] == [token]
    assert result["agent_fallback"]["strategy"] == "all_read_concepts"
    assert any(name == "knowledge_selection_fallback.json" for name, _ in agent.dumps)


def test_knowledge_loop_falls_back_after_two_empty_responses() -> None:
    state = _KnowledgeRunState()
    token = state.register_concept(
        {"kind": "concept", "path": "a.md", "content": "A"}
    )
    assert token is not None
    agent = LoopAgent(
        [
            {"role": "assistant", "content": ""},
            {"role": "assistant", "content": ""},
        ]
    )
    result = json.loads(_run(agent, phase="knowledge", state=state))
    assert result["selected_okf_tokens"] == [token]
    assert result["agent_fallback"]["strategy"] == "all_read_concepts"


def test_knowledge_concept_limit_disables_tools_on_next_model_request() -> None:
    state = _KnowledgeRunState()
    state.add_allowed_calls({"a.md": {"knowledge_read"}})

    tool_call = {
        "id": "call-1",
        "type": "function",
        "function": {
            "name": "okf__knowledge_read",
            "arguments": {"path": "a.md"},
        },
    }

    class KnowledgeSession:
        async def call_tool(self, name, arguments):
            assert name == "knowledge_read"
            assert arguments == {"path": "a.md"}
            return SimpleNamespace(
                isError=False,
                content=[
                    SimpleNamespace(
                        text=json.dumps(
                            {"kind": "concept", "path": "a.md", "content": "A"}
                        )
                    )
                ],
            )

    server_config = SimpleNamespace(
        name="okf",
        compress_result=False,
        compress_min_chars=12_000,
    )
    agent = LoopAgent(
        [
            {"role": "assistant", "content": "", "tool_calls": [tool_call]},
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "found_content": False,
                        "selected_okf_tokens": [],
                        "reason_code": "not_found",
                    }
                ),
            },
        ]
    )
    agent._requires_approval = lambda *args, **kwargs: False
    tools = [{"type": "function", "function": {"name": "okf__knowledge_read", "description": None, "parameters": {}}}]
    routes = {"okf__knowledge_read": (KnowledgeSession(), "knowledge_read", server_config)}

    result = json.loads(
        _run(
            agent,
            phase="knowledge",
            state=state,
            tools=tools,
            routes=routes,
            max_concept_reads=1,
        )
    )

    assert result["found_content"] is False
    assert result["reason_code"] == "not_found"
    assert agent.model_client.tool_sets[0] == tools
    assert agent.model_client.tool_sets[1] == []


def test_knowledge_loop_retries_premature_positive_then_accepts_not_applicable() -> None:
    state = _KnowledgeRunState()
    agent = LoopAgent(
        [
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "found_content": True,
                        "selected_okf_tokens": ["not-yet-valid"],
                    }
                ),
            },
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "found_content": False,
                        "selected_okf_tokens": [],
                        "reason_code": "not_applicable",
                    }
                ),
            },
        ]
    )

    result = json.loads(_run(agent, phase="knowledge", state=state))

    assert result["found_content"] is False
    assert result["reason_code"] == "not_applicable"
    assert len(agent.model_client.tool_sets) == 2


def test_knowledge_loop_falls_back_after_repeated_premature_positive() -> None:
    state = _KnowledgeRunState()
    premature = {
        "role": "assistant",
        "content": json.dumps(
            {
                "found_content": True,
                "selected_okf_tokens": ["not-yet-valid"],
            }
        ),
    }
    agent = LoopAgent(
        [premature.copy(), premature.copy(), premature.copy()]
    )

    result = json.loads(_run(agent, phase="knowledge", state=state))

    assert result["found_content"] is False
    assert result["reason_code"] == "retrieval_incomplete"
    assert result["agent_fallback"]["strategy"] == "no_read_concepts"
    assert any(
        name == "knowledge_selection_fallback.json"
        for name, _ in agent.dumps
    )


def test_knowledge_selection_only_mode_rejects_tools_then_falls_back() -> None:
    state = _KnowledgeRunState()
    token = state.register_concept(
        {"kind": "concept", "path": "a.md", "content": "A"}
    )
    assert token is not None

    invalid_selection = {
        "role": "assistant",
        "content": json.dumps(
            {
                "found_content": True,
                "selected_okf_tokens": ["bad-token"],
            }
        ),
    }
    rejected_tool_call = {
        "id": "call-1",
        "type": "function",
        "function": {
            "name": "okf__knowledge_read",
            "arguments": {"path": "another.md"},
        },
    }
    agent = LoopAgent(
        [
            invalid_selection,
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [rejected_tool_call],
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [rejected_tool_call],
            },
        ]
    )
    tools = [
        {
            "type": "function",
            "function": {"name": "okf__knowledge_read", "description": None, "parameters": {}},
        }
    ]

    result = json.loads(
        _run(agent, phase="knowledge", state=state, tools=tools)
    )

    assert result["found_content"] is True
    assert result["selected_okf_tokens"] == [token]
    assert result["agent_fallback"]["strategy"] == "all_read_concepts"
    assert agent.model_client.tool_sets[0] == tools
    assert agent.model_client.tool_sets[1] == []
    assert agent.model_client.tool_sets[2] == []
    assert len(agent.discarded) == 1


def test_knowledge_invalid_positive_cannot_be_corrected_to_false() -> None:
    state = _KnowledgeRunState()
    token = state.register_concept(
        {"kind": "concept", "path": "a.md", "content": "A"}
    )
    assert token is not None
    agent = LoopAgent(
        [
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "found_content": True,
                        "selected_okf_tokens": ["bad-token"],
                    }
                ),
            },
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "found_content": False,
                        "selected_okf_tokens": [],
                        "reason_code": "not_found",
                    }
                ),
            },
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "found_content": True,
                        "selected_okf_tokens": [token],
                    }
                ),
            },
        ]
    )

    result = json.loads(_run(agent, phase="knowledge", state=state))

    assert result["found_content"] is True
    assert result["selected_okf_tokens"] == [token]


def test_model_usage_diagnostics_reports_tokens_and_capacity(caplog):
    from cli_agent.models.model import TokenUsage
    agent = LoopAgent([{"role": "assistant", "content": "done"}])
    agent.model_client.model = "example/model"
    agent.model_client.context_length = 8000
    agent.model_client.last_finish_reason = "stop"
    agent.model_client.last_usage = TokenUsage(
        input_tokens=1000, output_tokens=25, total_tokens=1025,
    )
    with caplog.at_level("INFO", logger="cli_agent.models.model"):
        assert _run(agent) == "done"
    assert "model=example/model" in caplog.text
    assert "input_tokens=1000" in caplog.text
    assert "context_utilization_percent=12.5" in caplog.text
    assert "finish_reason=stop" in caplog.text


def test_model_usage_diagnostics_marks_missing_usage_unknown(caplog):
    agent = LoopAgent([{"role": "assistant", "content": "done"}])
    with caplog.at_level("INFO", logger="cli_agent.models.model"):
        assert _run(agent) == "done"
    assert "input_tokens=unknown" in caplog.text
    assert "context_utilization_percent=unknown" in caplog.text


def test_request_tool_limit_trims_batch_and_finalizes(monkeypatch):
    from cli_agent.runtime import product_phase
    seen = []

    async def dispatch(agent, *, tool_calls, calls, **kwargs):
        seen.extend(c["function"]["name"] for c in tool_calls)
        return calls + len(tool_calls), False

    monkeypatch.setattr(product_phase, "process_tool_calls", dispatch)
    tool = {"type": "function", "function": {"name": "os_read_file", "description": None, "parameters": {}}}
    call = lambda n: {"id": str(n), "type": "function", "function": {"name": "os_read_file", "arguments": {}}}
    agent = LoopAgent([
        {"role": "assistant", "tool_calls": [call(1), call(2), call(3)]},
        {"role": "assistant", "content": "answer"},
    ])
    agent._request_tool_limit = 2
    agent._request_tool_calls = 0
    assert _run(agent, tools=[tool]) == "answer"
    assert seen == ["os_read_file", "os_read_file"]
    assert agent._request_tool_calls == 2
    assert agent.model_client.tool_sets == [[tool], []]


def test_zero_request_tool_limit_hides_all_tools():
    agent = LoopAgent([{"role": "assistant", "content": "answer"}])
    agent._request_tool_limit = 0
    agent._request_tool_calls = 0
    assert _run(agent, tools=[{"function": {"name": "os_read_file"}}]) == "answer"
    assert agent.model_client.tool_sets == [[]]


def test_additional_knowledge_limit_hides_only_reentry(monkeypatch):
    from cli_agent.runtime import product_phase
    name = "knowledge_reentry__request_additional_knowledge"
    reentry = {"type": "function", "function": {"name": name, "description": None, "parameters": {}}}
    other = {"type": "function", "function": {"name": "os_analyze_image", "description": None, "parameters": {}}}

    async def dispatch(agent, *, tool_calls, calls, **kwargs):
        agent._knowledge_reentry_calls += 1
        return calls + len(tool_calls), False

    monkeypatch.setattr(product_phase, "process_tool_calls", dispatch)
    agent = LoopAgent([
        {"role": "assistant", "tool_calls": [{"id": "k", "function": {"name": name, "arguments": {}}}]},
        {"role": "assistant", "content": "answer"},
    ])
    agent.max_additional_knowledge_calls = 1
    agent._knowledge_reentry_calls = 0
    assert _run(agent, tools=[reentry, other]) == "answer"
    assert agent.model_client.tool_sets == [[reentry, other], [other]]


def test_knowledge_stops_after_four_rounds_without_progress() -> None:
    state = _KnowledgeRunState(allowed_calls={"area": {"knowledge_index"}})
    def rejected():
        return {"role": "assistant", "content": "", "tool_calls": [{
            "function": {"name": "okf__knowledge_index", "arguments": {"path": "invented"}}
        }]}
    agent = LoopAgent([rejected() for _ in range(4)])
    agent._requires_approval = lambda *args, **kwargs: False
    tools = [{"function": {"name": "okf__knowledge_index"}}]
    routes = {"okf__knowledge_index": (object(), "knowledge_index", SimpleNamespace(name="okf"))}
    result = json.loads(_run(agent, phase="knowledge", state=state, tools=tools, routes=routes))
    assert result["reason_code"] == "retrieval_incomplete"
    assert len(agent.model_client.tool_sets) == 4


def test_knowledge_stall_forces_selection_with_existing_concepts() -> None:
    state = _KnowledgeRunState()
    token = state.register_concept({"kind": "concept", "path": "a.md", "content": "A"})
    def rejected():
        return {"role": "assistant", "content": "", "tool_calls": [{
            "function": {"name": "okf__knowledge_index", "arguments": {"path": "invented"}}
        }]}
    agent = LoopAgent([rejected() for _ in range(4)] + [{
        "role": "assistant", "content": json.dumps({
            "found_content": True, "selected_okf_tokens": [token], "warnings": []
        })
    }])
    agent._requires_approval = lambda *args, **kwargs: False
    tools = [{"function": {"name": "okf__knowledge_index"}}]
    routes = {"okf__knowledge_index": (object(), "knowledge_index", SimpleNamespace(name="okf"))}
    result = json.loads(_run(agent, phase="knowledge", state=state, tools=tools, routes=routes))
    assert result["selected_okf_tokens"] == [token]
    assert agent.model_client.tool_sets[-1] == []


def test_knowledge_loop_canonicalizes_valid_fenced_selection() -> None:
    state = _KnowledgeRunState()
    token = state.register_concept({"kind": "concept", "path": "a.md", "content": "A"})
    selection = {"found_content": True, "selected_okf_tokens": [token], "warnings": []}
    agent = LoopAgent([{"role": "assistant", "content": "```json\n" + json.dumps(selection) + "\n```"}])
    assert json.loads(_run(agent, phase="knowledge", state=state)) == selection


def test_native_selection_opt_in_is_used_only_for_final_repair() -> None:
    state = _KnowledgeRunState(use_navigation_refs=True)
    token = state.register_concept({"kind": "concept", "path": "a.md", "content": "A"})
    selection = {"found_content": True, "selected_okf_tokens": [token], "warnings": [], "reason_code": "selected"}
    agent = LoopAgent([])
    calls = []

    class StructuredModel:
        supports_structured_output = True

        async def chat(self, *, messages, tools, response_schema=None):
            calls.append((list(tools), response_schema))
            if len(calls) == 1:
                return {"role": "assistant", "content": "invalid JSON"}
            return {"role": "assistant", "content": json.dumps(selection)}

    agent.model_client = StructuredModel()
    agent._okf_options = SimpleNamespace(structured_selection=True)
    assert json.loads(_run(agent, phase="knowledge", state=state)) == selection
    assert calls[0][1] is None
    assert calls[1][0] == [] and calls[1][1]["type"] == "object"


def test_chroma_initial_context_budget_requests_coverage_without_more_tools():
    state = _KnowledgeRunState(allow_empty_not_found=True, chroma_budget_exhausted=True)
    token = state.register_concept({"kind": "concept", "path": "chroma:a", "content": "A"})
    selection = {"found_content": True, "selected_okf_tokens": [token], "warnings": [],
                 "coverage": "partial", "covered_aspects": ["A"],
                 "open_questions": [{"question": "What is B?", "reason": "Missing.", "priority": "high"}]}
    agent = LoopAgent([{"role": "assistant", "content": json.dumps(selection)}])
    tools = [{"function": {"name": "vector__knowledge_search"}}]
    assert json.loads(_run(agent, phase="knowledge", state=state, tools=tools)) == selection
    assert agent.model_client.tool_sets == [[]]
    assert state.retrieval_limited
    assert state.limit_reason == "context_budget"


def test_knowledge_snapshot_captures_exact_pending_model_request_with_recovery() -> None:
    from cli_agent.runtime.knowledge_diagnostics import (
        knowledge_context_snapshots, start_knowledge_context,
    )

    agent = LoopAgent([])
    state = _KnowledgeRunState(use_navigation_refs=True)
    state.record_navigation_rejection("okf__knowledge_read", {"ref": "N99"})
    start_knowledge_context(agent, backend="okf")

    class TimingOutModel:
        async def chat(self, *, messages, tools):
            run = knowledge_context_snapshots(agent)[0]
            assert run["model_request_status"] == "running"
            assert run["messages"] == messages
            assert run["tools"] == tools
            assert "Host navigation recovery state" in messages[-1]["content"]
            raise TimeoutError("test")

    agent.model_client = TimingOutModel()
    import pytest
    with pytest.raises(TimeoutError):
        _run(agent, phase="knowledge", state=state)
    run = knowledge_context_snapshots(agent)[0]
    assert run["model_request_status"] == "failed"
    assert run["model_error_types"] == ["TimeoutError"]
    assert run["model_call_count"] == 1
    assert "Host navigation recovery state" in run["messages"][-1]["content"]
