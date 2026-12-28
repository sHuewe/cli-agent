"""Stage a validated MCP discovery catalog without changing live session state."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from cli_agent.security.tool_names import is_reserved_internal_tool_name
from cli_agent.state.agent_types import EffectToolSession, ServerConfig, ToolRoute


@dataclass(frozen=True)
class DiscoveredCatalog:
    definitions: list[dict[str, Any]]
    routes: dict[str, ToolRoute]
    identities: dict[str, tuple[str, str]]


def stage_catalog(
    server_config: ServerConfig,
    session: EffectToolSession,
    tools,
    *,
    known_identities: dict[str, tuple[str, str]],
    existing_routes: dict[str, ToolRoute],
    hide_os_vision: bool,
) -> DiscoveredCatalog:
    """Check all names, including historic identities, before publishing any."""
    native_names: set[str] = set()
    server_tools: list[dict[str, Any]] = []
    routes: dict[str, ToolRoute] = {}
    identities: dict[str, tuple[str, str]] = {}
    for tool in tools:
        if tool.name in native_names:
            raise RuntimeError(f"MCP server {server_config.name!r} offers duplicate tool name {tool.name!r}.")
        native_names.add(tool.name)
        if (server_config.name == "os" and getattr(server_config, "built_in", False)
                and tool.name == "analyze_image" and hide_os_vision):
            continue
        exposed_name = f"{server_config.name}__{tool.name}"
        # This name is handled inside the main model loop, not by
        # MCP routing. Reject any MCP spelling that would shadow it
        # before committing routes, tool definitions or identity state.
        if is_reserved_internal_tool_name(exposed_name):
            raise RuntimeError(
                f"MCP tool name {exposed_name!r} is reserved for an "
                "internal agent tool."
            )
        identity = (server_config.name, tool.name)
        known_identity = known_identities.get(exposed_name)
        if known_identity is not None and known_identity != identity:
            raise RuntimeError(
                f"MCP tool name {exposed_name!r} was already "
                f"used for {known_identity[0]!r}/{known_identity[1]!r} "
                f"and cannot be reused for {identity[0]!r}/{identity[1]!r} "
                "."
            )
        if exposed_name in existing_routes:
            raise RuntimeError(f"Duplicate tool name: {exposed_name}")
        identities[exposed_name] = identity
        routes[exposed_name] = (session, tool.name, server_config)
        server_tools.append({
            "type": "function",
            "function": {
                "name": exposed_name,
                "description": f"MCP-Server {server_config.name}: {tool.description or ''}",
                "parameters": tool.inputSchema,
            },
        })
    return DiscoveredCatalog(server_tools, routes, identities)
