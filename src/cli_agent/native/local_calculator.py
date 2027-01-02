"""Direct native calculation behind the managed product's effect broker.

This deliberately isn't a generic in-process MCP substitute. Only the fixed,
pure calculator can execute here; file/parser workers retain process isolation.
"""
from __future__ import annotations

from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
from pydantic import ValidationError
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RunUsage


def _no_model_request(*_args):
    raise RuntimeError("The local calculator cannot request a model.")


class NativeCalculatorSession:
    """Expose the native function through the existing managed route contract."""

    def __init__(self):
        from cli_agent.data.data_mcp_server import create_data_toolset
        from cli_agent.data.data_operations import DataOperations

        self._toolset = create_data_toolset(DataOperations(None), access="none")
        self._context = RunContext(deps=None, model=FunctionModel(_no_model_request), usage=RunUsage())
        self._tool = None
        self._closed = False

    async def list_tools(self) -> ListToolsResult:
        if self._closed:
            raise PermissionError("Calculator session closed.")
        tools = await self._toolset.get_tools(self._context)
        if set(tools) != {"calculate"}:
            raise RuntimeError("Unexpected local calculator catalog.")
        registered = self._toolset.tools["calculate"]
        if registered.requires_approval or registered.function_schema.takes_ctx:
            raise RuntimeError("Unexpected local calculator contract.")
        self._tool = tools["calculate"]
        definition = self._tool.tool_def
        return ListToolsResult(tools=[Tool(
            name=definition.name, description=definition.description,
            inputSchema=definition.parameters_json_schema,
        )])

    async def call_tool(self, name: str, arguments: dict) -> CallToolResult:
        if self._closed or self._tool is None or name != "calculate":
            raise PermissionError("Undiscovered or unavailable local tool.")
        try:
            if not isinstance(arguments, dict) or set(arguments) != {"expression"}:
                raise ValueError("Invalid calculator arguments.")
            args = self._tool.args_validator.validate_python(arguments, strict=True)
            result = await self._toolset.call_tool(name, args, self._context, self._tool)
        except (ValidationError, ModelRetry, ValueError):
            return CallToolResult(content=[TextContent(
                type="text", text="Calculator rejected the expression.",
            )], isError=True)
        if not isinstance(result, str):
            raise RuntimeError("Unexpected local calculator result.")
        return CallToolResult(content=[TextContent(type="text", text=result)])

    def close(self):
        self._closed = True
        self._tool = None
