"""The graph receives a detached, non-authoritative projection."""
from types import SimpleNamespace

import pytest

from cli_agent.native.runtime import ProjectedModel


@pytest.mark.parametrize("raw", [None, "", [], "null", "false", '{"x":'])
async def test_invalid_args_only_have_inert_graph_placeholder(raw):
    phase, original = phase_for(raw)
    response = await ProjectedModel(phase).request(None, None, SimpleNamespace(function_tools=[]))
    assert response.parts[0].args == {}
    assert original["function"]["arguments"] is raw


def phase_for(raw):
    original = {"id": "id", "function": {"name": "tool", "arguments": raw}}

    async def request(_tools):
        return {"role": "assistant", "tool_calls": [original]}

    return SimpleNamespace(
        agent=SimpleNamespace(model_client=SimpleNamespace()), offered=[], request=request,
    ), original


async def test_decoded_sdk_arguments_are_detached_recursively():
    raw = {"nested": [{"value": "original"}]}
    phase, original = phase_for(raw)
    response = await ProjectedModel(phase).request(None, None, SimpleNamespace(function_tools=[]))
    response.parts[0].args["nested"][0]["value"] = "modified by graph"
    assert original["function"]["arguments"] == {"nested": [{"value": "original"}]}
