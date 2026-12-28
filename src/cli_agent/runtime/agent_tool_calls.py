"""Guarded execution of one admitted backend tool batch.

Pydantic AI owns deferred requests and results. The product owns exact route
authorization, schema validation, approvals and raw MCP response delivery.
"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from cli_agent.context.agent_knowledge import _KnowledgeRunState
from cli_agent.native.tool_results import record_tool_result
from cli_agent.platform.telemetry import span, mark_error
from cli_agent.runtime.debug_trace import trace_event
from cli_agent.runtime.knowledge_tool_calls import KnowledgeToolBatch
from cli_agent.runtime.generic_knowledge import SourceRegistry, knowledge_catalog
from cli_agent.runtime.skills import SKILL_TOOL_NAMES, READ_SKILL_RESOURCE, READ_SKILL_CONTEXT, ACTIVATE_SKILL, UnknownSkillError
from cli_agent.runtime.sandbox_tools import is_sandbox_tool_name, SandboxInputError
from cli_agent.runtime.tool_result_delivery import deliver_mcp_result
from cli_agent.security.audit import record_security_event
from cli_agent.security.mcp_limits import MCP_TOOL_CALL_TIMEOUT_SECONDS, await_mcp_operation
from cli_agent.security.mcp_schema_guard import validate_mcp_tool_arguments_async
from cli_agent.security.tool_arguments import parse_tool_arguments
from cli_agent.state.agent_types import ToolRoute
from cli_agent.state.product_sources import product_result_metadata

logger = logging.getLogger("cli_agent.runtime.agent_tool_calls")


def _route_still_authorized(agent, exposed_name, route, routes, enabled_server_names, phase):
    """Match the live route (including session identity), not the admitted catalog."""
    if phase == "knowledge" and getattr(agent, "_knowledge_config", None) is not None:
        return knowledge_catalog(agent)[1].get(exposed_name) is route
    if phase != "knowledge" and not getattr(route[2], "main_enabled", True):
        return False
    if (phase != "knowledge" or getattr(agent, "_flow_tool_allowlist", None) is not None):
        if hasattr(agent, "_tool_is_enabled") and not agent._tool_is_enabled(exposed_name):
            return False
    live_routes = getattr(agent, "_knowledge_routes" if phase == "knowledge" else "_tool_routes", routes)
    if live_routes.get(exposed_name) is not route:
        return False
    if enabled_server_names is not None:
        live_servers = getattr(agent, "_active_servers", enabled_server_names)
        if route[2].name not in live_servers:
            return False
    return True


async def _execute_skill_effect(agent, phase, name, arguments, call_id):
    """Run a scoped skill resource or sandbox operation, not a generic tool."""
    status = "success"
    source = False
    attributes = {}
    try:
        if phase == "sub" and (name == ACTIVATE_SKILL
                or getattr(agent, "_sub_run_artifact_refs", None) is None):
            raise ValueError("Skill tool is not available in this delegated scope.")
        if phase not in {"main", "sub"} or name not in {
            t["function"]["name"] for t in agent._skill_tools()
        }:
            raise ValueError("Skill tool is not available in this phase.")
        if is_sandbox_tool_name(name):
            approval_context = getattr(agent, "_agui_approval_call_id", None)
            agent._agui_approval_call_id = call_id
            try:
                result = await agent._sandbox_tools.call(agent, name, arguments)
            finally:
                agent._agui_approval_call_id = approval_context
            metadata = json.loads(result)
            artifacts = metadata["artifacts"]
            for item in artifacts:
                payload = agent._result_artifacts.read_registered(item["artifact"])
                if len(payload) != item["size"]:
                    raise ValueError("Invalid registered sandbox artifact.")
            attributes = product_result_metadata(
                sandbox_artifacts=artifacts, sandbox_exit_code=metadata["exit_code"],
            )
            # A received execution report is a successful retrieval even if
            # the executed program exits nonzero.
            source = True
            if metadata["exit_code"] != 0:
                status = "error"
        else:
            result = agent._skills.call(name, arguments)
            source = name in {READ_SKILL_RESOURCE, READ_SKILL_CONTEXT}
    except UnknownSkillError as exc:
        status, result = "error", str(exc)
    except SandboxInputError as exc:
        # Only explicit validation errors carry safe public guidance.
        status, result = "error", f"Sandbox input validation failed: {exc}"
    except Exception:
        status = "error"
        result = ("Sandbox operation failed: invalid, unauthorized, unavailable or over quota."
                  if is_sandbox_tool_name(name) else
                  "Skill operation failed: invalid, unavailable or unreadable skill/resource.")
    return status, result, source, attributes


async def _dispatch_native_effect(agent, phase, messages, tool_call, name, arguments):
    """Share the product result lifecycle for A2A, skills and sandbox effects."""
    callback = getattr(agent, "event_callback", None)
    call_id = str(tool_call.get("id") or uuid.uuid4().hex)
    if callback is not None:
        await callback("tool_started", {"call_id": call_id, "tool": name})
    if name.startswith("a2a__"):
        from cli_agent.runtime.a2a_client import dispatch_a2a
        status, result = await dispatch_a2a(agent, name, arguments, call_id, phase=phase)
        source = status == "success" and phase in {"main", "sub"}
        attributes = {}
    else:
        status, result, source, attributes = await _execute_skill_effect(
            agent, phase, name, arguments, call_id,
        )
    trace_event(agent, "tool.result", phase=phase, tool=name, call_id=call_id, result=result, status=status)
    record_security_event(agent, "native_tool_result", status, identifier=name)
    message = {"role": "tool", "tool_call_id": call_id, "content": result}
    record_tool_result(agent, message, name, success=status == "success" or source,
                       source=source, snapshot=result, attributes=attributes)
    messages.append(message)
    if callback is not None:
        await callback("tool_finished", {"call_id": call_id, "tool": name, "status": status})


@dataclass(frozen=True)
class _Call:
    """One tool call and its canonical message/rejection destinations."""

    agent: Any
    phase: str
    messages: list[dict[str, Any]]
    assistant_message: dict[str, Any]
    tool_call: dict[str, Any]
    transient_rejections: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]

    name: Any

    def reject(self, reason):
        message = self.agent._append_tool_error(self.messages, self.tool_call, self.name, reason)
        self.transient_rejections.append((self.assistant_message, self.tool_call, message))


def _tool_is_disabled(call):
    agent, phase, name = call.agent, call.phase, call.name
    return (
        (phase != "knowledge" or getattr(agent, "_flow_tool_allowlist", None) is not None)
        and isinstance(name, str)
        and hasattr(agent, "_tool_is_enabled")
        and not agent._tool_is_enabled(name)
    )


async def _admit_mcp_call(call, routes, enabled_server_names, knowledge_batch, arguments):
    agent, phase, exposed_name = call.agent, call.phase, call.name
    route = routes.get(exposed_name)
    if (route is None
            or (phase == "knowledge" and getattr(agent, "_knowledge_config", None) is not None
                and knowledge_catalog(agent)[1].get(exposed_name) is not route)
            or (phase != "knowledge" and not getattr(route[2], "main_enabled", True))):
        record_security_event(agent, "tool_rejected", "unknown")
        call.reject(
            f"MCP tool {exposed_name!r} does not exist or is "
            "currently unavailable. Use only a "
            "tool from the current tool list.",
        )
        return None
    _, original_name, server_config = route
    if enabled_server_names is not None and server_config.name not in enabled_server_names:
        record_security_event(agent, "tool_rejected", "disabled", identifier=exposed_name)
        call.reject(
            f"MCP tool {exposed_name!r} is unavailable because "
            f"MCP server {server_config.name!r} is disabled. "
            "Do not call it again. Use only an "
            "tool from the current tool list.",
        )
        return None
    arguments = knowledge_batch.resolve_arguments(call, original_name, arguments)
    if arguments is None:
        return None
    input_schema = agent._tool_input_schema(exposed_name, phase=phase)
    if input_schema is None:
        logger.error("tool_call_schema_missing phase=%s name=%s", phase, exposed_name)
        raise RuntimeError(
            f"No registered input schema is available for MCP tool {exposed_name!r}."
        )
    validation_error = await validate_mcp_tool_arguments_async(
        tool_name=str(exposed_name), schema=input_schema, arguments=arguments,
    )
    if validation_error is not None:
        record_security_event(agent, "tool_rejected", "schema_rejected", identifier=exposed_name)
        call.reject(
            "Tool arguments do not match the input schema provided "
            f"by the MCP server: {validation_error}",
        )
        logger.info("tool_call_schema_rejected phase=%s name=%s", phase, exposed_name)
        return None
    return route, arguments


async def _approve_mcp_call(call, route, arguments):
    agent, exposed_name, tool_call = call.agent, call.name, call.tool_call
    _, original_name, server_config = route
    if not agent._requires_approval(server_config, original_name, exposed_name=exposed_name):
        return True
    event_id = str(tool_call.get("id") or uuid.uuid4().hex)
    approval_context = getattr(agent, "_agui_approval_call_id", None)
    agent._agui_approval_call_id = event_id
    try:
        approved = await agent._approve_tool_call(exposed_name, arguments)
    finally:
        agent._agui_approval_call_id = approval_context
    if approved:
        return True
    record_security_event(agent, "tool_rejected", "denied", identifier=exposed_name)
    # AG-UI may already have advertised this ID in its approval interrupt.
    if (getattr(agent, "_agui_frontend_tools", None) is not None
            or getattr(agent, "_sdk_event_reporting", False)):
        callback = getattr(agent, "event_callback", None)
        if callback is not None:
            if getattr(agent, "_sdk_event_reporting", False):
                await callback("tool_started", {"call_id": event_id, "tool": exposed_name})
            await callback("tool_finished", {
                "call_id": event_id, "tool": exposed_name, "status": "denied",
            })
    call.reject(
        "This mutating tool call was not authorized by an explicit "
        "user approval. Do not retry it unless the user explicitly "
        "approves the action.",
    )
    return False


async def _dispatch_mcp_call(call, route, arguments, routes, enabled_server_names,
                             knowledge_batch, knowledge_call_key):
    """Keep live route authorization adjacent to the raw MCP call."""
    agent, phase, exposed_name, tool_call = call.agent, call.phase, call.name, call.tool_call
    session, original_name, server_config = route
    event_callback = getattr(agent, "event_callback", None)
    event_id = str(tool_call.get("id") or uuid.uuid4().hex)
    recorder = getattr(agent, "_sdk_tool_argument_recorder", None)
    if recorder is not None:
        recorder(event_id, arguments)
    if event_callback is not None:
        await event_callback(
            "tool_started",
            {"call_id": event_id, "tool": exposed_name},
        )
    # Approval and tool_started can await user/UI code that revokes a
    # grant or closes/replaces its connection. Never send on a stale
    # route. No await separates this check from entering call_tool.
    if not _route_still_authorized(agent, exposed_name, route, routes, enabled_server_names, phase):
        record_security_event(agent, "tool_rejected", "disabled", identifier=exposed_name)
        call.reject("The tool or its connection is no longer authorized. No tool call was sent.")
        if event_callback is not None:
            await event_callback("tool_finished", {
                "call_id": event_id, "tool": exposed_name, "status": "denied",
            })
        return
    trace_event(agent, "tool.dispatched", phase=phase, tool=exposed_name, call_id=event_id)
    record_security_event(agent, "tool_dispatch", "started", identifier=exposed_name)
    try:
        with span("mcp.call", phase=phase, server=server_config.name,
                  tool=str(exposed_name)) as mcp_span:
            result = await await_mcp_operation(
                session.call_tool(original_name, arguments),
                timeout_seconds=getattr(agent, "mcp_tool_timeout", MCP_TOOL_CALL_TIMEOUT_SECONDS),
                operation=f"MCP-Tool {exposed_name!r}",
            )
            if getattr(result, "isError", False):
                mark_error(mcp_span, "mcp_result_error")
    except BaseException as exc:
        trace_event(agent, "tool.error", phase=phase, tool=exposed_name, call_id=event_id, error_type=type(exc).__name__)
        record_security_event(agent, "tool_result", "error", identifier=exposed_name)
        # Always balance TOOL_CALL_START, including timeout and cancellation.
        if event_callback is not None:
            await event_callback(
                "tool_finished",
                {"call_id": event_id, "tool": exposed_name, "status": "error"},
            )
        if isinstance(exc, Exception):
            logger.error(
                "tool_call_failed phase=%s name=%s error_type=%s",
                phase, exposed_name, type(exc).__name__,
            )
        raise
    await deliver_mcp_result(
        call, route, arguments, result, event_id, event_callback,
        knowledge_batch=knowledge_batch, knowledge_call_key=knowledge_call_key,
    )


async def _execute_call(call, routes, enabled_server_names, knowledge_batch):
    agent, phase, exposed_name, tool_call = call.agent, call.phase, call.name, call.tool_call
    function = tool_call.get("function", {})
    raw_arguments = function.get("arguments")
    trace_event(agent, "tool.requested", phase=phase, tool=exposed_name,
                call_id=tool_call.get("id"), arguments=raw_arguments)
    try:
        arguments = parse_tool_arguments(raw_arguments)
    except ValueError as exc:
        record_security_event(agent, "tool_rejected", "invalid_arguments")
        call.reject(str(exc))
        return
    if _tool_is_disabled(call):
        record_security_event(agent, "tool_rejected", "disabled")
        call.reject(
            f"MCP tool {exposed_name!r} is disabled for this session. "
            "Do not call it again. Use only an "
            "enabled tool from the current tool list.",
        )
        return
    if knowledge_batch.generic is not None:
        live_route = knowledge_catalog(agent)[1].get(exposed_name)
        if (knowledge_batch.generic.limited or live_route is None
                or live_route is not routes.get(exposed_name)):
            call.reject("Tool is not available in the current Knowledge scope or budget.")
            return
    if isinstance(exposed_name, str) and (
        exposed_name.startswith("a2a__") or exposed_name in SKILL_TOOL_NAMES
        or is_sandbox_tool_name(exposed_name)
    ):
        await _dispatch_native_effect(agent, phase, call.messages, tool_call, exposed_name, arguments)
        return

    admitted = await _admit_mcp_call(call, routes, enabled_server_names, knowledge_batch, arguments)
    if admitted is None:
        return
    route, arguments = admitted
    if not await _approve_mcp_call(call, route, arguments):
        return
    allowed, key = knowledge_batch.admit(call, route[1], arguments, routes)
    if not allowed:
        return
    await _dispatch_mcp_call(call, route, arguments, routes, enabled_server_names, knowledge_batch, key)


async def process_tool_calls(
    agent: Any,
    *,
    assistant_message: dict[str, Any],
    messages: list[dict[str, Any]],
    tool_calls: list[dict[str, Any]],
    routes: dict[str, ToolRoute],
    enabled_server_names: set[str] | None,
    max_tool_calls: int,
    phase: str,
    knowledge_state: _KnowledgeRunState | None,
    max_concept_reads: int | None,
    calls: int,
    knowledge_selection_only_mode: bool,
    transient_rejections: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
) -> tuple[int, bool]:
    """Preserve batch ordering, call counts and the transient rejection contract."""
    generic = knowledge_state if isinstance(knowledge_state, SourceRegistry) else None
    knowledge_batch = KnowledgeToolBatch(None if generic is not None else knowledge_state,
                                       max_concept_reads, knowledge_selection_only_mode,
                                       generic=generic)
    primary_knowledge_call = tool_calls[0] if phase == "knowledge" and generic is None and tool_calls else None
    for tool_call in tool_calls:
        parallel_rejected = primary_knowledge_call is not None and tool_call is not primary_knowledge_call
        if not parallel_rejected:
            calls += 1
            if calls > max_tool_calls:
                raise RuntimeError(f"Abbruch in Phase {phase!r} nach {max_tool_calls} Tool-Aufrufen.")
        # Snapshot the admitted name before any user/UI callback can await.
        call = _Call(
            agent, phase, messages, assistant_message, tool_call, transient_rejections,
            tool_call.get("function", {}).get("name"),
        )
        if parallel_rejected:
            call.reject(
                "The Knowledge run permits exactly one "
                "Knowledge tool call per model response. First evaluate the result "
                "of the first call, then determine whether "
                "another call is necessary.",
            )
            logger.info("knowledge_parallel_tool_call_rejected name=%s", call.name)
            continue
        await _execute_call(call, routes, enabled_server_names, knowledge_batch)
    return calls, knowledge_batch.limit_notice_pending
