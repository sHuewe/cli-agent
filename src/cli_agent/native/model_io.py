"""Native model exchange with explicit product and legacy-client boundaries.

The managed agent graph and guarded provider exchange native messages and
tool definitions. Product history, policy dispatch and diagnostics continue
to use the existing public wire format. Injected chat-only SDK clients are
adapted here, not in every phase. No model reply is authority for an effect.
"""
from __future__ import annotations

import copy
import json
from typing import Sequence

from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, SystemPromptPart,
    TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.output import OutputObjectDefinition
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RequestUsage

from cli_agent.native.phase_output import TextPhaseOutput, supports_native_output
from cli_agent.native.provider import model_prompt_content, product_messages, product_response, product_tool_definition
from cli_agent.runtime.debug_trace import trace_model_request, traced_chat
from cli_agent.security.tool_arguments import parse_tool_arguments


def model_visible_messages(messages: Sequence[ModelMessage]) -> list[ModelMessage]:
    """Lower host-specific parts to native chat parts without a JSON round trip.

    Preserve the product's model-visible projection: no diagnostic metadata,
    reasoning parts, orphan tool returns, or unsupported native inputs.
    Evidence source labels are explicit data, not privileged prompt parts.
    """
    visible: list[ModelMessage] = []
    calls: dict[str, str] = {}
    for message in messages:
        if isinstance(message, ModelResponse):
            parts = []
            text = "".join(p.content for p in message.parts if isinstance(p, TextPart))
            if text:
                parts.append(TextPart(text))
            for part in message.parts:
                if isinstance(part, ToolCallPart):
                    calls[part.tool_call_id] = part.tool_name
                    parts.append(ToolCallPart(part.tool_name, copy.deepcopy(part.args), part.tool_call_id))
            if parts:
                visible.append(ModelResponse(parts=parts))
            continue
        for part in message.parts:
            if isinstance(part, SystemPromptPart):
                native = SystemPromptPart(part.content)
            elif isinstance(part, ToolReturnPart):
                if part.tool_call_id not in calls:
                    continue
                content = part.content if isinstance(part.content, str) else json.dumps(part.content, ensure_ascii=False)
                native = ToolReturnPart(calls[part.tool_call_id], content, part.tool_call_id)
            else:
                text, images = model_prompt_content(part)
                native = UserPromptPart([text, *images] if images else text)
            visible.append(ModelRequest(parts=[native]))
    return visible


def _legacy_response(message, client, *, require_role: bool) -> ModelResponse:
    """Preserve raw arguments even when malformed; admission must see them."""
    if not isinstance(message, dict) or (require_role and message.get("role") != "assistant"):
        raise ValueError("Invalid assistant response")
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise ValueError("Invalid assistant response content.")
    parts = [TextPart(content)] if content else []
    for call in message.get("tool_calls") or ():
        function = call.get("function") or {}
        parts.append(ToolCallPart(
            function.get("name"), copy.deepcopy(function.get("arguments")), call.get("id"),
        ))
    usage = getattr(client, "last_usage", None)
    return ModelResponse(parts=parts, model_name=str(getattr(client, "model", "cli-agent")),
                         usage=RequestUsage(input_tokens=getattr(usage, "input_tokens", 0) or 0,
                                            output_tokens=getattr(usage, "output_tokens", 0) or 0))


async def request_model(agent, phase: str, messages: Sequence[ModelMessage],
                        tools: Sequence[ToolDefinition], *, client=None,
                        response_schema=None, require_role=True, output_tools=(),
                        text_output: TextPhaseOutput | None = None) -> ModelResponse:
    """Send only the authorized native chat request; adapt legacy clients once.

    Only explicit phase output contracts are forwarded; graph-native/built-in
    tools, provider settings and private tool annotations are not forwarded.
    """
    client = agent.model_client if client is None else client
    visible = model_visible_messages(messages)
    function_tools = [ToolDefinition(name=t.name, description=t.description,
                                    parameters_json_schema=copy.deepcopy(t.parameters_json_schema))
                      for t in tools]
    if text_output is not None and (output_tools or response_schema is not None
                                    or text_output.mode not in {"prompted", "native"}):
        raise ValueError("Text phase output cannot be combined with another output contract.")
    if not supports_native_output(client):
        if output_tools or text_output is not None:
            raise RuntimeError("Structured phase output requires native model requests.")
        # The published injected-client protocol remains unchanged.
        kwargs = {"response_schema": response_schema} if response_schema is not None else {}
        result = await traced_chat(agent, phase, client=client, messages=product_messages(visible),
                                   tools=[product_tool_definition(t) for t in function_tools], **kwargs)
        return _legacy_response(result, client, require_role=require_role)
    outputs = [ToolDefinition(name=t.name, description=t.description, kind="output",
                              parameters_json_schema=copy.deepcopy(t.parameters_json_schema))
               for t in output_tools]
    if outputs and (response_schema is not None or {t.name for t in outputs} & {t.name for t in function_tools}):
        raise ValueError("Output tools must be separate from effect tools and native response schemas.")
    params = ModelRequestParameters(
        function_tools=function_tools,
        output_tools=outputs,
        output_mode=(text_output.mode if text_output is not None else
                     "tool" if outputs else "native" if response_schema is not None else "text"),
        allow_text_output=not outputs,
        output_object=(copy.deepcopy(text_output.object) if text_output is not None else
                       OutputObjectDefinition(response_schema, name="agent_response", strict=True)
                       if response_schema is not None else None),
        # The schema is already present in the authoritative system prompt.
        prompted_output_template=False if text_output is not None else None,
    )
    return await trace_model_request(
        agent, phase, client, lambda: client.request_native(visible, None, params),
        lambda: {"messages": product_messages(visible),
                 "tools": [product_tool_definition(t) for t in [*function_tools, *outputs]],
                 "response_schema": text_output.object.json_schema if text_output is not None else response_schema,
                 **({"output_mode": text_output.mode} if text_output is not None else {})},
        product_response,
    )


def admitted_graph_response(response: ModelResponse, admitted: dict) -> ModelResponse:
    """Give the graph safe, detached arguments and product-issued call IDs.

    The raw response in the product dispatcher remains authoritative. Invalid
    raw arguments have already been rejected (or are rejected by the planning
    effect boundary); they get only an inert graph-routing placeholder.
    """
    parts = []
    if not admitted.get("tool_calls"):
        if admitted.get("content"):
            parts.append(TextPart(admitted["content"]))
    else:
        for call in admitted["tool_calls"]:
            function = call["function"]
            try:
                arguments = parse_tool_arguments(function.get("arguments"))
            except ValueError:
                arguments = {}
            # Use only the admitted detached snapshot, never re-read a raw
            # provider object that might have changed after an awaited hook.
            parts.append(ToolCallPart(str(function.get("name") or ""),
                                      copy.deepcopy(arguments), call["id"]))
    return ModelResponse(parts=parts, model_name=response.model_name, usage=response.usage)
