"""Product-owned MCP identity, instruction-trust and approval policy.

The methods operate on the live session registry. They neither connect to an
MCP server nor dispatch a call. The effect broker must still recheck the
admitted route before invoking the transport. Keep the existing audit and
approval callback contract independent of Pydantic AI's deferred tool calls.
"""
from __future__ import annotations

import logging
import sys
from typing import Any

from cli_agent.runtime.debug_trace import trace_event
from cli_agent.security.audit import record_security_event
from cli_agent.security.mcp_contracts import tool_contract_fingerprint
from cli_agent.settings.admin_config import TrustedMcpServer, _normalize_mcp_url
from cli_agent.state.agent_permissions import WRITE_TOOLS
from cli_agent.state.agent_types import ServerConfig

# Preserve the established diagnostic channel across the extraction.
logger = logging.getLogger("cli_agent.runtime.agent")


class McpAuthorizationMixin:
    def _resolve_stdio_value(self, value: str) -> str:
        return (
            value.replace("{python}", sys.executable)
            .replace("{workspace_directory}", str(self.workspace_directory))
            .replace("{project_directory}", str(self.workspace_directory))
            .replace("{config_file}", str(self.config_file))
        )

    def _resolve_http_value(self, value: str) -> str:
        unsupported = tuple(
            placeholder
            for placeholder in ("{python}", "{config_file}")
            if placeholder in value
        )
        if unsupported:
            placeholders = ", ".join(unsupported)
            raise ValueError(
                "HTTP MCP values support only managed runtime placeholders "
                "{workspace_directory} und {project_directory}; "
                f"not allowed: {placeholders}."
            )
        return (
            value.replace("{workspace_directory}", str(self.workspace_directory))
            .replace("{project_directory}", str(self.workspace_directory))
        )

    def _trusted_server_matches(self, server_config: ServerConfig, trusted: TrustedMcpServer) -> bool:
        if getattr(server_config, "built_in", False):
            return False
        if server_config.name != trusted.name or server_config.transport != trusted.transport:
            return False

        if server_config.transport == "streamable_http":
            if server_config.url is None or trusted.url is None:
                return False
            try:
                configured_url = _normalize_mcp_url(
                    self._resolve_http_value(server_config.url),
                    section=f"MCP-Server {server_config.name!r}",
                )
                trusted_url = _normalize_mcp_url(
                    self._resolve_http_value(trusted.url),
                    section=f"Trusted MCP-Server {trusted.name!r}",
                )
                configured_headers = tuple(
                    sorted(
                        (key.casefold(), self._resolve_http_value(value))
                        for key, value in server_config.headers.items()
                    )
                )
                trusted_headers = tuple(
                    sorted(
                        (key.casefold(), self._resolve_http_value(value))
                        for key, value in trusted.headers
                    )
                )
            except ValueError:
                return False
            return configured_url == trusted_url and configured_headers == trusted_headers

        if server_config.command is None or trusted.command is None:
            return False
        configured_command = self._resolve_stdio_value(server_config.command)
        trusted_command = self._resolve_stdio_value(trusted.command)
        configured_args = tuple(
            self._resolve_stdio_value(value) for value in server_config.args
        )
        trusted_args = tuple(
            self._resolve_stdio_value(value) for value in trusted.args
        )
        configured_env = tuple(
            sorted(
                (key, self._resolve_stdio_value(value))
                for key, value in server_config.env.items()
            )
        )
        trusted_env = tuple(
            sorted(
                (key, self._resolve_stdio_value(value))
                for key, value in trusted.env
            )
        )
        return configured_command == trusted_command and configured_args == trusted_args and configured_env == trusted_env

    def _http_bearer_token_env(self, server_config: ServerConfig) -> str | None:
        if server_config.transport != "streamable_http":
            return None
        for trusted in self.mcp_policy.trusted_servers:
            if (
                trusted.bearer_token_env is not None
                and self._trusted_server_matches(server_config, trusted)
            ):
                return trusted.bearer_token_env
        return None

    def _instructions_are_trusted(self, server_config: ServerConfig) -> bool:
        if getattr(server_config, "built_in", False):
            return True
        return any(trusted.trust_instructions and self._trusted_server_matches(server_config, trusted) for trusted in self.mcp_policy.trusted_servers)

    def _current_tool_contract(self, server_name: str, tool_name: str) -> str | None:
        exposed_name = f"{server_name}__{tool_name}"
        for tool in self._server_tools.get(server_name, ()):
            function = tool.get("function", {})
            if function.get("name") != exposed_name:
                continue
            return tool_contract_fingerprint(
                tool_name,
                function.get("parameters", {}),
                function.get("description"),
            )
        return None

    def _is_admin_auto_approved(self, server_config: ServerConfig, tool_name: str) -> bool:
        for trusted in self.mcp_policy.trusted_servers:
            approval = next((item for item in trusted.auto_approve_tools if item.name == tool_name), None)
            if approval is None or not self._trusted_server_matches(server_config, trusted):
                continue
            current_contract = self._current_tool_contract(server_config.name, tool_name)
            if current_contract is None:
                record_security_event(self, "mcp_contract", "missing", identifier=f"{server_config.name}__{tool_name}")
                logger.warning("mcp_auto_approval_contract_missing server=%s tool=%s", server_config.name, tool_name)
                return False
            if current_contract != approval.contract_sha256:
                record_security_event(self, "mcp_contract", "mismatch", identifier=f"{server_config.name}__{tool_name}")
                logger.warning("mcp_auto_approval_contract_mismatch server=%s tool=%s expected=%s actual=%s", server_config.name, tool_name, approval.contract_sha256, current_contract)
                return False
            return True
        return False

    def _requires_approval(self, server_config: ServerConfig, tool_name: str, exposed_name: str | None = None) -> bool:
        if exposed_name is not None and exposed_name in self._session_approved_tools:
            record_security_event(self, "tool_approval", "session", identifier=exposed_name)
            return False
        if not getattr(server_config, "built_in", False):
            if self._is_admin_auto_approved(server_config, tool_name):
                record_security_event(self, "tool_approval", "admin_contract", identifier=exposed_name)
                return False
            return True
        if server_config.name == "os" and tool_name == "analyze_image":
            # Reading locally does not authorize transmitting the image to a model.
            return True
        if tool_name in WRITE_TOOLS:
            return bool(getattr(server_config, "allow_write_files", lambda: False)())
        return False

    async def _approve_tool_call(self, tool_name: str, arguments: dict[str, Any]) -> bool:
        # Events contain metadata only; approval arguments are sent solely to
        # the trusted Python callback and never to general event consumers.
        # A session grant must never outlive the MCP connection for which
        # it was requested. Capture its identity before UI/callback awaits.
        original_route = getattr(self, "_tool_routes", {}).get(tool_name)
        callback = getattr(self, "event_callback", None)
        call_id = getattr(self, "_agui_approval_call_id", None)
        if callback is not None:
            await callback("approval_requested", {"tool": tool_name, "call_id": call_id})
        trace_call_id = call_id or getattr(self, "_debug_approval_call_id", None)
        trace_event(self, "approval.requested", tool=tool_name, call_id=trace_call_id, arguments=arguments)
        decision: bool | str = False
        if self.approval_callback is None:
            logger.warning("tool_call_rejected name=%s reason=approval_callback_missing", tool_name)
        else:
            try:
                decision = await self.approval_callback(tool_name, arguments)
            except Exception as exc:
                logger.error("tool_call_approval_failed name=%s error_type=%s", tool_name, type(exc).__name__)
        if isinstance(decision, str) and decision.casefold() == "session":
            if original_route is not None and (
                getattr(self, "_tool_routes", {}).get(tool_name) is not original_route
                or original_route[2].name not in self._active_servers
            ):
                approved, status = False, "denied"
            else:
                self._session_approved_tools.add(tool_name)
                approved, status = True, "session"
        elif decision is True:
            approved, status = True, "approved"
        else:
            approved, status = False, "denied"
            if decision is not False:
                logger.warning("tool_call_rejected name=%s reason=invalid_approval_decision", tool_name)
        trace_event(self, "approval.decided", tool=tool_name, call_id=trace_call_id, status=status)
        record_security_event(self, "tool_approval", status, identifier=tool_name)
        if callback is not None:
            await callback("approval_decided", {
                "tool": tool_name, "call_id": call_id, "status": status,
            })
        return approved
