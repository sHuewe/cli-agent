"""Contract tests for the native request path and compatibility boundary."""
from types import SimpleNamespace
import json

import pytest
from pydantic_ai.messages import (
    BinaryContent, ModelRequest, ModelResponse, SystemPromptPart, TextPart,
    ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RequestUsage

from cli_agent.models.model import ModelRequestError, ModelRetryPolicy, RetryingModelClient, TokenUsage
from cli_agent.native.model_io import request_model, model_visible_messages
from cli_agent.native.provider import native_messages, product_messages, product_response
from cli_agent.native.isolated_phase import run_isolated_phase


class NativeClient:
    model = "native-test"
    base_url = "http://localhost:8000/v1"
    last_usage = None

    def __init__(self):
        self.usage_history = []
        self.requests = []
        self.outputs = []

    async def chat(self, *args, **kwargs):
        pytest.fail("Native transport must not round-trip via chat().")

    async def request_native(self, messages, settings, params):
        self.requests.append((messages, settings, params))
        output = self.outputs.pop(0)
        if isinstance(output, BaseException):
            raise output
        self.last_usage = TokenUsage(2, 1, 3)
        self.usage_history.append(self.last_usage)
        return output


@pytest.mark.asyncio
async def test_native_model_boundary_retains_types_and_retry_without_json_projection(monkeypatch):
    from cli_agent.native import model_io
    raw = NativeClient()
    reply = ModelResponse(parts=[TextPart("done")], usage=RequestUsage(input_tokens=2, output_tokens=1))
    raw.outputs = [ModelRequestError("retry", retryable=True), reply]
    client = RetryingModelClient(raw, ModelRetryPolicy(max_attempts=2, initial_delay_seconds=0))
    agent = SimpleNamespace(model_client=client)
    def no_product_projection(*args, **kwargs):
        pytest.fail("A trace-disabled native request must not serialize its history.")
    monkeypatch.setattr(model_io, "product_messages", no_product_projection)
    messages = [ModelRequest(parts=[SystemPromptPart("rules"), UserPromptPart("request")])]
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    tool = ToolDefinition(name="read", description="Allowed", parameters_json_schema=schema,
                          metadata={"private": "do not forward"}, kind="external")
    result = await request_model(agent, "main", messages, [tool])
    assert result is reply
    assert len(raw.requests) == 2
    for visible, settings, params in raw.requests:
        assert all(isinstance(m, ModelRequest) for m in visible)
        assert settings is None
        assert params.function_tools[0].parameters_json_schema == schema
        assert params.function_tools[0].metadata is None
        assert params.function_tools[0].kind == "function"
        assert not params.native_tools and not params.output_tools
        assert params.function_tools[0].parameters_json_schema is not schema
    assert client.last_usage.total_tokens == 3


@pytest.mark.asyncio
async def test_native_model_boundary_structured_output_is_explicit():
    client = NativeClient()
    client.outputs = [ModelResponse(parts=[TextPart('{"ok":true}')])]
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    await request_model(SimpleNamespace(model_client=client), "knowledge", [], [], response_schema=schema)
    params = client.requests[0][2]
    assert params.output_mode == "native"
    assert params.output_object.json_schema == schema
    assert params.output_object.strict


@pytest.mark.asyncio
async def test_output_tools_are_separate_native_definitions():
    client = NativeClient()
    reply = ModelResponse(parts=[ToolCallPart("final_result", '{"plan":null}', "result")])
    client.outputs = [reply]
    agent = SimpleNamespace(model_client=client)
    schema = {"type": "object", "properties": {"plan": {"type": "null"}}, "required": ["plan"]}
    output = ToolDefinition(name="final_result", kind="output", parameters_json_schema=schema,
                            metadata={"private": "do not forward"})
    effect = ToolDefinition(name="read", kind="external")
    assert await request_model(agent, "planning", [], [effect], output_tools=[output]) is reply
    params = client.requests[0][2]
    assert [t.name for t in params.function_tools] == ["read"]
    assert params.output_mode == "tool" and not params.allow_text_output
    assert [t.name for t in params.output_tools] == ["final_result"]
    assert params.output_tools[0].kind == "output"
    assert params.output_tools[0].metadata is None
    assert params.output_tools[0].parameters_json_schema == schema
    assert params.output_tools[0].parameters_json_schema is not schema
    with pytest.raises(ValueError, match="separate"):
        await request_model(agent, "planning", [], [output], output_tools=[output])
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_legacy_client_boundary_preserves_raw_args_and_scope():
    class LegacyClient:
        model = "legacy"
        base_url = "http://localhost:8000/v1"
        last_usage = None
        usage_history = []

        async def chat(self, messages, tools, **kwargs):
            assert messages == [{"role": "user", "content": "request"}]
            assert tools == [{"type": "function", "function": {
                "name": "read", "description": "Read", "parameters": {"type": "object"}}}]
            assert kwargs == {}
            return {"role": "assistant", "tool_calls": [
                {"id": None, "function": {"name": "read", "arguments": '{"x":1,"x":2}'}},
            ]}

    client = RetryingModelClient(LegacyClient(), ModelRetryPolicy())
    response = await request_model(SimpleNamespace(model_client=client), "main",
                                   native_messages([{"role": "user", "content": "request"}]),
                                   [ToolDefinition(name="read", description="Read",
                                                   parameters_json_schema={"type": "object"})])
    assert isinstance(response, ModelResponse)
    assert response.parts[0].args == '{"x":1,"x":2}'
    assert product_response(response)["tool_calls"][0]["id"] is None


def test_native_request_projection_excludes_private_metadata_and_orphans():
    messages = [
        ModelResponse(parts=[ToolCallPart("read", {"_meta": "legitimate argument"}, "call")]),
        ModelRequest(parts=[
            ToolReturnPart("read", "visible", "call", metadata={"private": "snapshot"}, outcome="failed"),
            ToolReturnPart("other", "orphan", "unknown"),
            UserPromptPart("user"),
        ]),
    ]
    projected = model_visible_messages(messages)
    assert product_messages(projected) == [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call", "type": "function", "function": {"name": "read", "arguments": {"_meta": "legitimate argument"}}}]},
        {"role": "tool", "tool_call_id": "call", "content": "visible"},
        {"role": "user", "content": "user"},
    ]
    assert projected[1].parts[0].metadata is None
    assert messages[1].parts[0].metadata == {"private": "snapshot"}


def test_native_request_projection_rejects_malformed_binary_image():
    messages = [ModelRequest(parts=[UserPromptPart(["inspect", BinaryContent(b"bad", media_type="image/png")])])]
    with pytest.raises(ValueError, match="Invalid image attachment"):
        model_visible_messages(messages)


@pytest.mark.asyncio
async def test_isolated_phase_uses_native_transport_and_has_no_tools():
    client = NativeClient()
    client.outputs = [ModelResponse(parts=[TextPart("isolated result")])]
    agent = SimpleNamespace(model_client=client)
    result = await run_isolated_phase(agent, "evidence_validation", client=client,
                                     messages=[{"role": "system", "content": "rules"},
                                               {"role": "user", "content": "verify"}])
    assert result == {"role": "assistant", "content": "isolated result"}
    assert len(client.requests) == 1
    assert not client.requests[0][2].function_tools
    assert not client.requests[0][2].output_tools


@pytest.mark.asyncio
async def test_native_trace_records_the_visible_request_and_raw_response(tmp_path):
    from cli_agent.runtime.debug_trace import DebugTrace

    client = NativeClient()
    client.outputs = [ModelResponse(parts=[ToolCallPart("read", '{"x":1,"x":2}', "next")])]
    writer = DebugTrace(tmp_path)
    agent = SimpleNamespace(model_client=client, _debug_trace=writer)
    messages = [
        ModelResponse(parts=[ToolCallPart("read", {}, "previous")]),
        ModelRequest(parts=[ToolReturnPart("read", "visible", "previous",
                                          metadata={"private": "do-not-export"})]),
    ]
    tool = ToolDefinition(name="read", description="Read",
                          parameters_json_schema={"type": "object"})
    await request_model(agent, "main", messages, [tool])
    trace_text = writer.path.read_text(encoding="utf-8")
    request, response = [json.loads(line) for line in trace_text.splitlines()]
    assert request["event"] == "llm.request"
    assert request["data"]["messages"] == product_messages(client.requests[0][0])
    assert request["data"]["tools"][0]["function"]["name"] == "read"
    assert response["event"] == "llm.response"
    assert response["data"]["message"]["tool_calls"][0]["function"]["arguments"] == '{"x":1,"x":2}'
    assert "do-not-export" not in trace_text


@pytest.mark.parametrize("image", [
    BinaryContent(b"RIFF" + b"\0" * 4 + b"WEBP", media_type="image/webp"),
    BinaryContent(b"\x89PNG\r\n\x1a\n" + b"\0" * (4 * 1024 * 1024), media_type="image/png"),
])
@pytest.mark.asyncio
async def test_isolated_phase_preserves_strict_user_image_policy(image):
    from pydantic_ai.models import ModelRequestParameters
    from cli_agent.native.isolated_phase import IsolatedPhaseModel

    client = NativeClient()
    model = IsolatedPhaseModel(SimpleNamespace(model_client=client), "evidence_validation", client)
    with pytest.raises(ValueError, match="Image must"):
        await model.request([ModelRequest(parts=[UserPromptPart(["inspect", image])])],
                            None, ModelRequestParameters())
    assert not client.requests
