"""Direct SDK MCP calls outside model conversations."""
from __future__ import annotations

import copy
import json
import uuid
from dataclasses import dataclass
from typing import Any

from cli_agent.runtime.debug_trace import trace_event, trace_mcp_result
from cli_agent.security.mcp_limits import (
    MCP_TOOL_CALL_TIMEOUT_SECONDS, await_mcp_operation,
    enforce_mcp_tool_result_limit,
)
from cli_agent.security.mcp_schema_guard import validate_mcp_tool_arguments_async
from cli_agent.data.select_arguments import (
    is_builtin_select_data, normalize_select_data_arguments, select_data_validation_hint,
)


def _result_text(result: Any) -> str:
    """Keep MCP text content distinct from optional structured output."""
    content = getattr(result, "content", ())
    parts = [
        item.text for item in content
        if isinstance(getattr(item, "text", None), str)
    ]
    if parts:
        return "\n".join(parts)
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return json.dumps(structured, ensure_ascii=False)
    return str(content)


@dataclass(frozen=True)
class DirectMcpResult:
    name: str
    text: str
    is_error: bool
    structured_content: Any = None


class McpInterface:
    """Instance-bound facade; executes calls on the owning worker task."""

    def __init__(self, agent: Any) -> None:
        self._agent = agent

    async def call_tool(
        self, name: str, arguments: Any = None, /, **kwargs: Any,
    ) -> DirectMcpResult:
        if not isinstance(name, str) or not name:
            raise ValueError("Tool name must be a nonempty string")
        if arguments is not None and kwargs:
            raise TypeError("Pass arguments or keyword arguments, not both")
        payload = kwargs if kwargs else arguments
        return await self._agent._request("mcp_call_tool", (name, payload))


async def execute_direct_tool(runtime: Any, name: str, supplied: Any) -> DirectMcpResult:
    """No LLM run, history entry, evidence, or event callback mutation."""
    if not runtime._tool_is_enabled(name):
        raise ValueError(f"Tool {name!r} is disabled")
    route = runtime._tool_routes.get(name)
    if route is None:
        raise ValueError(f"Unknown or unavailable MCP tool: {name!r}")
    session, native_name, server = route
    # This is an internal adapter to an LLM-backed knowledge sub-run, not
    # an ordinary MCP endpoint. Invoking it would mutate conversation-run
    # state and incur model usage outside ask().
    if server.name == "knowledge_reentry":
        raise ValueError("Internal knowledge reentry cannot be called directly")
    if server.name not in runtime._active_servers:
        raise ValueError(f"MCP server {server.name!r} is disabled")
    schema = runtime._tool_input_schema(name, phase="main")
    if schema is None:
        raise RuntimeError(f"Missing input schema for {name!r}")
    properties = schema.get("properties", {})
    if supplied is None:
        args = {}
    elif isinstance(supplied, dict):
        args = dict(supplied)
    else:
        if not isinstance(properties, dict) or len(properties) != 1:
            raise TypeError("Positional value requires exactly one schema property")
        key = next(iter(properties))
        args = {key: supplied}

    call_id = uuid.uuid4().hex
    trace_event(runtime, "tool.requested", phase="sdk.direct", tool=name, call_id=call_id, arguments=args)
    builtin_select = is_builtin_select_data(server, native_name)
    if builtin_select:
        args = normalize_select_data_arguments(args)
    validation_error = await validate_mcp_tool_arguments_async(
        tool_name=name, schema=schema, arguments=args,
    )
    if validation_error is not None:
        raise ValueError(f"Invalid MCP tool arguments: {validation_error}"
                         + (" " + select_data_validation_hint(validation_error) if builtin_select else ""))
    if runtime._requires_approval(server, native_name, exposed_name=name):
        # Keep trace correlation without changing the existing approval callback
        # protocol or exposing data to normal events.
        previous_id = getattr(runtime, "_debug_approval_call_id", None)
        runtime._debug_approval_call_id = call_id
        try:
            approved = await runtime._approve_tool_call(name, args)
        finally:
            runtime._debug_approval_call_id = previous_id
        if not approved:
            raise PermissionError(f"Tool invocation denied: {name}")
    try:
        result = await await_mcp_operation(
            session.call_tool(native_name, args),
            timeout_seconds=getattr(runtime, "mcp_tool_timeout", MCP_TOOL_CALL_TIMEOUT_SECONDS),
            operation=f"MCP-Tool {name!r}",
        )
    except BaseException as exc:
        trace_event(runtime, "tool.error", phase="sdk.direct", tool=name, call_id=call_id, error_type=type(exc).__name__)
        raise
    trace_mcp_result(runtime, result, phase="sdk.direct", tool=name, call_id=call_id)
    text = enforce_mcp_tool_result_limit(_result_text(result))
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        # The text block may be tiny even when a server returns an enormous
        # structured payload. Check the complete JSON representation before
        # copying or returning it, independently of the text limit.
        enforce_mcp_tool_result_limit(json.dumps(structured, ensure_ascii=False))
    return DirectMcpResult(
        name=name, text=text,
        is_error=bool(getattr(result, "isError", False)),
        structured_content=copy.deepcopy(structured),
    )
