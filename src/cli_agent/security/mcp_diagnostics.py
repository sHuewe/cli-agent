"""Keep third-party wire diagnostics out of managed application logging.

A logger's filters are not applied to records propagated from its children.
Attach filters to the actual emitters, including the SDK's direct root
logging calls. Never format untrusted messages, arguments or exceptions.
"""
from __future__ import annotations

import logging
from importlib.util import find_spec
from pathlib import Path


# Audited emitters in the locked MCP/FastMCP clients and HTTP transport.
# Keep this inventory under review when upgrading these dependencies.
_WIRE_LOGGERS = (
    "mcp", "mcp.client", "mcp.client.stdio", "mcp.client.streamable_http",
    "mcp.client.sse", "mcp.client.websocket", "mcp.client.auth.oauth2",
    "mcp.client.auth.utils", "mcp.shared.session", "mcp.shared.tool_name_validation",
    "fastmcp", "fastmcp.settings", "fastmcp.client", "fastmcp.client.client",
    "fastmcp.client.tasks", "fastmcp.client.logging", "fastmcp.client.from_server",
    "fastmcp.client.progress", "fastmcp.client.oauth_callback",
    "fastmcp.client.auth.oauth", "fastmcp.client.auth.bearer",
    "fastmcp.client.mixins.prompts", "fastmcp.client.mixins.resources",
    "fastmcp.client.mixins.tools", "fastmcp.client.mixins.task_management",
    "fastmcp.client.transports.stdio", "fastmcp.client.transports.inference",
    "fastmcp.client.transports.config", "fastmcp.utilities.authorization",
    "fastmcp.utilities.token_cache", "fastmcp.utilities.version_check",
    "pydantic_ai.mcp", "httpx", "httpcore", "httpcore.connection",
    "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks",
)


class _DropWireRecord(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return False


class _DropDependencySource(logging.Filter):
    """Only block dependency-originated records on shared logger names."""

    def __init__(self) -> None:
        super().__init__()
        self._roots = tuple(
            Path(location).resolve()
            for package in ("mcp", "fastmcp", "httpx", "httpcore")
            if (spec := find_spec(package)) is not None
            for location in spec.submodule_search_locations or ()
        )

    def filter(self, record: logging.LogRecord) -> bool:
        path = Path(record.pathname).resolve()
        return not any(path.is_relative_to(root) for root in self._roots)


def install_managed_mcp_diagnostics() -> None:
    """Install idempotent, process-scoped filters; keep host handlers intact.

    The SDK also uses logging.warning/exception directly (root) and the
    generic logger "client". Filter those by source, not by logger name.
    """
    for name in _WIRE_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, _DropWireRecord) for f in logger.filters):
            logger.addFilter(_DropWireRecord())
    for logger in (logging.getLogger(), logging.getLogger("client")):
        if not any(isinstance(f, _DropDependencySource) for f in logger.filters):
            logger.addFilter(_DropDependencySource())
