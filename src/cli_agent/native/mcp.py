"""Native MCP connection lifecycle on the existing guarded streams.

The native MCPToolset owns the client handshake and discovery. Keep the raw
MCP result at the product boundary, since native model-result mapping discards
protocol metadata used by artifacts and user-directed messages. No sampling,
elicitation, OAuth, ambient credentials, automatic task invocation, or
native telemetry is enabled by this adapter.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastmcp import Client
from fastmcp.client.transports import ClientTransport
from pydantic_ai.mcp import MCPToolset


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
        return list(result.tools)


class NativeMCPSession:
    """Raw MCP result facade for the approved product effect dispatcher."""

    def __init__(self, toolset):
        self.toolset = toolset

    async def list_tools(self):
        return SimpleNamespace(tools=await self.toolset.list_tools())

    async def call_tool(self, name, arguments):
        # Calling the raw session preserves isError, structuredContent and
        # _meta, without FastMCP injecting ambient trace context or logging
        # the remote tool error body in a span.
        return await self.toolset.client.session.call_tool(name, arguments)


def create_native_mcp(read, write, session_factory, *, timeout):
    client = BoundedMCPClient(GuardedStreams(read, write, session_factory),
                             init_timeout=timeout, auto_initialize=True)
    return MCPToolset(client, include_instructions=False, cache_tools=False,
                      prefer_tasks=False, tool_error_behavior="error")
