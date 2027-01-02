from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from mcp.types import CallToolResult, ListToolsResult

from cli_agent.settings.config import McpServerConfig


@dataclass(frozen=True)
class _RuntimeMcpServerConfig:
    """Minimal MCP config used only for the internal OKF stdio process."""

    name: str
    transport: str = "stdio"
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    compress_result: bool = False
    compress_min_chars: int = 12_000
    built_in: bool = True


ServerConfig = McpServerConfig | _RuntimeMcpServerConfig
class EffectToolSession(Protocol):
    """Discovered tool catalog and raw result interface used by the broker."""

    async def list_tools(self) -> ListToolsResult: ...

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult: ...


ToolRoute = tuple[EffectToolSession, str, ServerConfig]
ApprovalCallback = Callable[[str, dict[str, Any]], Awaitable[bool | str]]
UserMessageCallback = Callable[[str, str | None], Awaitable[None]]
