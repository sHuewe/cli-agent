"""Native MCP connection lifecycle on the existing guarded streams.

The native MCPToolset owns the client handshake and discovery. Keep the raw
MCP result at the product boundary, since native model-result mapping discards
protocol metadata used by artifacts and user-directed messages. No sampling,
elicitation, OAuth, ambient credentials, automatic task invocation, or
native telemetry is enabled by this adapter.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from mcp.types import ListToolsResult

from fastmcp import Client
from fastmcp.client.transports import ClientTransport
from pydantic_ai.mcp import MCPToolset
from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import ApprovalRequiredToolset, WrapperToolset
from dataclasses import dataclass

from cli_agent.security.mcp_limits import MAX_MCP_TOOLS_PER_SERVER


class GuardedStreams(ClientTransport):
    """Reuse the already authorized stdio/HTTP stream pair exactly once."""

    def __init__(self, read, write, session_factory):
        self.read, self.write = read, write
        self.session_factory = session_factory
        self.entered = False

    @asynccontextmanager
    async def connect_session(self, **session_kwargs):
        if self.entered:
            raise RuntimeError("The guarded MCP transport cannot reconnect automatically.")
        self.entered = True
        # The product deliberately does not enable client-side sampling,
        # elicitation or roots. Keep its cancellable MCP SDK session.
        async with self.session_factory(self.read, self.write) as session:
            yield session


class BoundedMCPClient(Client):
    async def list_tools(self, max_pages=1):
        # The earlier product contract used one list_tools response. Do not
        # let automatic pagination accumulate unbounded metadata before the
        # product validates counts, lengths and schemas.
        result = await self.session.list_tools()
        if getattr(result, "nextCursor", None):
            raise RuntimeError("Paginated MCP tool catalogs are not supported.")
        if len(result.tools) > MAX_MCP_TOOLS_PER_SERVER:
            raise RuntimeError("Too many MCP tools in the server catalog.")
        return list(result.tools)


class NativeMCPSession:
    """Raw MCP result facade for the approved product effect dispatcher."""

    def __init__(self, toolset):
        self.toolset = toolset
        self._discovered = frozenset()

    async def list_tools(self):
        self._discovered = frozenset()
        result = ListToolsResult(tools=await self.toolset.list_tools())
        self._discovered = frozenset(tool.name for tool in result.tools)
        return result

    async def call_tool(self, name, arguments):
        if name not in self._discovered:
            raise PermissionError("MCP tool was not discovered on this connection.")
        # Calling the raw session preserves isError, structuredContent and
        # _meta, without FastMCP injecting ambient trace context or logging
        # the remote tool error body in a span.
        return await self.toolset.client.session.call_tool(name, arguments)


class RegisteredDataMCPSession(NativeMCPSession):
    """Refresh the private registration snapshot before invoking the Data worker."""

    def __init__(self, toolset, store, registry_file):
        super().__init__(toolset)
        self.store = store
        self.registry_file = registry_file

    async def call_tool(self, name, arguments):
        if name not in self._discovered:
            raise PermissionError("MCP tool was not discovered on this connection.")
        self.store.write_worker_registry(self.registry_file)
        return await super().call_tool(name, arguments)


@dataclass
class AuthorizedMCPTools(WrapperToolset):
    """Native Agent integration with an explicit, immutable tool-name scope.

    The transport must already have been authorized by the host. Native
    ApprovalRequiredToolset gates all allowed calls; a fresh discovery never
    silently grants a new tool. The product keeps its more restrictive raw
    protocol/schema/approval handling rather than using model-result mapping.
    """

    allowed: frozenset[str]

    def __post_init__(self):
        if isinstance(self.allowed, str) or any(not isinstance(name, str) or not name for name in self.allowed):
            raise ValueError("MCP allowlist requires exact, nonempty tool names.")
        self.allowed = frozenset(self.allowed)

    async def get_tools(self, ctx):
        return {name: tool for name, tool in (await super().get_tools(ctx)).items()
                if name in self.allowed}

    async def call_tool(self, name, tool_args, ctx, tool):
        if name not in self.allowed:
            raise ModelRetry("MCP tool is not authorized.")
        return await super().call_tool(name, tool_args, ctx, tool)


def approved_mcp_tools(toolset: MCPToolset, *, allowed: frozenset[str]):
    """Attach an already guarded MCP connection to a normal native Agent."""
    return AuthorizedMCPTools(ApprovalRequiredToolset(toolset), allowed)


def create_native_mcp(read, write, session_factory, *, timeout):
    client = BoundedMCPClient(GuardedStreams(read, write, session_factory),
                             init_timeout=timeout, auto_initialize=True)
    return MCPToolset(client, include_instructions=False, cache_tools=False,
                      prefer_tasks=False, tool_error_behavior="error")
