"""Proof-of-concept tests for the Pydantic AI foundation.

These tests demonstrate:
- AgentFactory / RunContext interface
- Structured output
- Tool call
- Streaming
- A real (local) HTTP test provider using an in-process mock transport
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel

from cli_agent.native import AgentFactory, DefaultRunContext, create_poc_agent
from cli_agent.native.factory import echo_tool


@pytest.mark.asyncio
async def test_factory_creates_agent_with_structured_output() -> None:
    factory = AgentFactory(model=TestModel())
    agent = factory.create(
        instructions="Return a short answer.",
        output_type=str,
    )
    result = await agent.run("Hello", deps=DefaultRunContext())
    assert isinstance(result.output, str)
    assert result.output


@pytest.mark.asyncio
async def test_poc_tool_call_and_structured_output() -> None:
    model = TestModel(call_tools=["echo_tool"])
    agent = create_poc_agent(model=model, with_tool=True)
    result = await agent.run(
        "Please echo 'foundation' and summarize.",
        deps=DefaultRunContext(session_id="test-1"),
    )
    assert result.output.answer
    # The tool was registered
    tool_names = list(agent._function_toolset.tools.keys())
    assert "echo_tool" in tool_names


@pytest.mark.asyncio
async def test_poc_streaming() -> None:
    model = TestModel(custom_output_text="streamed answer")
    agent = create_poc_agent(model=model, with_tool=False, output_type=str)
    chunks: list[str] = []
    async with agent.run_stream("Stream please", deps=DefaultRunContext()) as stream:
        async for text in stream.stream_text():
            chunks.append(text)
    assert "".join(chunks)


class _OpenAIMockTransport(httpx.AsyncBaseTransport):
    """Minimal in-process transport that speaks a subset of the OpenAI chat API."""

    def __init__(self) -> None:
        self._calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._calls += 1
        if self._calls == 1:
            body = {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1_700_000_000,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "echo_tool",
                                        "arguments": json.dumps({"message": "http"}),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }
        else:
            body = {
                "id": "chatcmpl-2",
                "object": "chat.completion",
                "created": 1_700_000_001,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": '{"answer": "echo:http", "source": "poc"}',
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            }
        return httpx.Response(200, json=body, request=request)


@pytest.mark.asyncio
async def test_real_http_test_provider() -> None:
    """Run the PoC agent against a real HTTP transport that simulates an OpenAI endpoint.

    No external network is used; the transport is injected into the OpenAI provider.
    """
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    transport = _OpenAIMockTransport()
    client = httpx.AsyncClient(transport=transport)
    provider = OpenAIProvider(http_client=client, api_key="test", base_url="https://test.invalid/v1")
    model = OpenAIChatModel("test-model", provider=provider)

    agent = create_poc_agent(model=model, with_tool=True)
    result = await agent.run("Echo http", deps=DefaultRunContext())
    assert result.output.answer
    assert "http" in result.output.answer or "echo" in result.output.answer.lower()
    await client.aclose()
