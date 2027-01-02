from __future__ import annotations

import asyncio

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


def _run(agent, *, phase="main", state=None, tools=None, routes=None):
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
