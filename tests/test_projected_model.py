"""The graph receives a detached, non-authoritative projection."""
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart, ModelRequest, UserPromptPart
from pydantic_ai.tools import ToolDefinition

from cli_agent.native.model_io import admitted_graph_response
from cli_agent.native.provider import product_response
from cli_agent.native.phase_graph import ProjectedModel


@pytest.mark.parametrize("raw", [None, "", [], "null", "false", '{"x":'])
def test_invalid_args_only_have_inert_graph_placeholder(raw):
    response = ModelResponse(parts=[ToolCallPart("tool", raw, "id")])
    original = product_response(response)
    graph = admitted_graph_response(response, original)
    assert graph.parts[0].args == {}
    assert original["tool_calls"][0]["function"]["arguments"] == raw
    assert response.parts[0].args is raw


def test_decoded_sdk_arguments_are_detached_recursively():
    raw = {"nested": [{"value": "original"}]}
    response = ModelResponse(parts=[ToolCallPart("tool", raw, "provider-id")])
    original = product_response(response)
    # Product admission can replace a reused/missing provider ID.
    original["tool_calls"][0]["id"] = "authorized-id"
    graph = admitted_graph_response(response, original)
    assert graph.parts[0].tool_call_id == "authorized-id"
    graph.parts[0].args["nested"][0]["value"] = "modified by graph"
    assert original["tool_calls"][0]["function"]["arguments"] == {"nested": [{"value": "original"}]}
    assert raw == {"nested": [{"value": "original"}]}


async def test_projected_model_uses_effective_native_tool_definitions_and_history():
    allowed = ToolDefinition(name="allowed", description="Effective schema",
                             parameters_json_schema={"type": "object"})
    denied = ToolDefinition(name="denied")
    messages = [ModelRequest(parts=[UserPromptPart("model-visible history")])]
    expected = ModelResponse(parts=[ToolCallPart("allowed", {}, "id")])

    async def request(tools, *, projected):
        assert tools == [allowed]
        assert tools[0] is allowed
        assert projected is messages
        return expected

    phase = SimpleNamespace(agent=SimpleNamespace(model_client=SimpleNamespace()),
                            offered_names={"allowed"}, native_evidence_names={"evidence"},
                            request=request)
    response = await ProjectedModel(phase).request(
        messages, None, SimpleNamespace(function_tools=[allowed, denied]))
    assert response is expected
