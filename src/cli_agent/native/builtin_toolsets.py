"""One native function registry, optional MCP worker export.

The managed agent executes through its product-owned deferred effect broker.
MCP workers expose the very same registered Python functions; this export is
a transport boundary, not a second implementation or an approval mechanism.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from mcp.types import CallToolResult
from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset


# Worker-only protocol return: preserve structuredContent, isError and _meta.
# Native Agents must not serialize a raw MCP dataset into model history.
MCP_RAW_RESULT = "cli_agent_mcp_raw_result"
RAW_RESULT_METADATA = {MCP_RAW_RESULT: True}


def export_mcp_tools(server, toolset: FunctionToolset):
    """Expose native tool functions to an explicitly trusted MCP worker host.

    MCP generates the public wire schemas from the same signatures. Native
    approvals are not carried over that wire: the managed effect broker (or
    the standalone MCP consumer) is responsible for effect authorization.
    """
    for tool in toolset.tools.values():
        options = {"structured_output": False} if (tool.metadata or {}).get(MCP_RAW_RESULT) else {}
        server.tool(**options)(tool.function)
    return server


class ProtectedFunctionToolset(FunctionToolset):
    """Fixed host-policy tools with content-free native rejection responses."""

    def __init__(self, *, rejection_errors: tuple[type[Exception], ...], **kwargs):
        super().__init__(**kwargs)
        self._rejection_errors = rejection_errors

    async def call_tool(self, name, tool_args, ctx, tool) -> Any:
        try:
            return await super().call_tool(name, tool_args, ctx, tool)
        except self._rejection_errors:
            # Policy/validation errors may embed original tool arguments.
            # The direct native path must not dump an exception traceback or
            # turn it into model-visible host path details.
            raise ModelRetry("Operation rejected by the configured tool policy.") from None


class DataFunctionToolset(ProtectedFunctionToolset):
    """Native data tools with an explicit trusted raw-result handoff.

    Without an artifact handler, tools that produce raw structured datasets
    are not offered to a native Agent. The worker export deliberately retains
    their raw functions for the product's existing artifact broker.
    """

    def __init__(self, *, artifact_handler: Callable[[CallToolResult], str] | None = None, **kwargs):
        super().__init__(**kwargs)
        self._artifact_handler = artifact_handler

    async def get_tools(self, ctx):
        tools = await super().get_tools(ctx)
        if self._artifact_handler is None:
            tools = {
                name: tool for name, tool in tools.items()
                if not (tool.tool_def.metadata or {}).get(MCP_RAW_RESULT)
            }
        return tools

    async def call_tool(self, name, tool_args, ctx, tool) -> Any:
        if ((tool.tool_def.metadata or {}).get(MCP_RAW_RESULT)
                and self._artifact_handler is None):
            raise ModelRetry("This data tool requires a trusted artifact handler.")
        result = await super().call_tool(name, tool_args, ctx, tool)
        if isinstance(result, CallToolResult):
            if self._artifact_handler is None:
                raise ModelRetry("This data tool requires a trusted artifact handler.")
            # A host is trusted to persist/authorize the dataset and return
            # model-safe metadata. Do not return or log its exception contents.
            try:
                metadata = self._artifact_handler(result)
                if not isinstance(metadata, str) or len(metadata.encode("utf-8")) > 5_000:
                    raise ValueError("Invalid metadata")
            except Exception:
                raise ModelRetry("Data artifact handoff failed.") from None
            return metadata
        return result
