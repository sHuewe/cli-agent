from __future__ import annotations

from cli_agent.runtime.debug_trace import trace_event, trace_mcp_result

from cli_agent.security.audit import record_security_event

import copy
import json
import logging
import posixpath
import uuid
from typing import Any

from cli_agent.context.agent_knowledge import (
    _register_chroma_results,
    KnowledgeCallKey,
    _KnowledgeRunState,
    _knowledge_allowed_calls,
    _knowledge_call_key,
    _knowledge_document,
    _knowledge_result_with_agent_selection,
    _knowledge_result_without_repository_ids,
    _normalize_knowledge_path,
    tool_result_text,
)
from cli_agent.runtime.knowledge_trace import trace_observe
from cli_agent.runtime.skills import SKILL_TOOL_NAMES, READ_SKILL_RESOURCE, READ_SKILL_CONTEXT, ACTIVATE_SKILL, UnknownSkillError
from cli_agent.runtime.sandbox_tools import is_sandbox_tool_name, SandboxInputError
from cli_agent.platform.telemetry import span, mark_error
from cli_agent.state.agent_types import ToolRoute
from cli_agent.state.evidence_tools import annotate_source_result
from cli_agent.security.mcp_limits import (
    MCP_TOOL_CALL_TIMEOUT_SECONDS,
    await_mcp_operation,
    enforce_mcp_tool_result_limit,
)
from cli_agent.security.mcp_schema_guard import validate_mcp_tool_arguments_async
from cli_agent.security.tool_arguments import parse_tool_arguments
from cli_agent.security.mcp_result_artifacts import ArtifactError, ONLY_METADATA_TO_LLM_KEY
from cli_agent.state.message_visibility import (
    CLI_AGENT_MESSAGE_TO_USER_META_KEY,
    MCP_USER_MESSAGE_ROLE,
    MCP_USER_MESSAGE_TYPE,
)

logger = logging.getLogger("cli_agent.runtime.agent_tool_calls")


def _knowledge_path_correction(
    state: _KnowledgeRunState, requested_path: str, routes: dict[str, ToolRoute],
) -> str:
    """Suggest only exact, previously offered and currently available calls."""
    candidates = {requested_path}
    if posixpath.basename(requested_path) == "index.md":
        candidates.add(posixpath.dirname(requested_path) or ".")
    else:
        candidates.add(posixpath.join(requested_path, "index.md"))
    suggestions = []
    for path in sorted(candidates):
        for tool in sorted(state.allowed_calls.get(path, ())):
            name = f"okf__{tool}"
            if name in routes:
                arguments = {"path": path}
                suggestions.append({
                    "tool": name,
                    "arguments": arguments,
                    "already_completed": _knowledge_call_key(tool, arguments) in state.seen_calls,
                })
    if not suggestions:
        return " Choose a previously offered path; do not guess a new path."
    return (
        " Previously offered alternatives (use existing results if already completed): "
        + json.dumps(suggestions, ensure_ascii=False)
    )


def _message_to_user(result: Any) -> str | None:
    meta = getattr(result, "meta", None)
    if not isinstance(meta, dict):
        return None
    extension = meta.get(CLI_AGENT_MESSAGE_TO_USER_META_KEY)
    if extension is None:
        return None
    if not isinstance(extension, dict):
        logger.warning("mcp_message_to_user_invalid reason=not_object")
        return None
    text = extension.get("text")
    if not isinstance(text, str) or not text.strip():
        logger.warning("mcp_message_to_user_invalid reason=missing_text")
        return None
    return enforce_mcp_tool_result_limit(text.strip())


def _route_still_authorized(agent, exposed_name, route, routes, enabled_server_names, phase):
    """Match the live route (including session identity), not the admitted catalog."""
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
    knowledge_concept_limit_notice_pending = False

    primary_knowledge_call = tool_calls[0] if phase == "knowledge" else None
    for tool_call in tool_calls:
        if (
            primary_knowledge_call is not None
            and tool_call is not primary_knowledge_call
        ):
            function = tool_call.get("function", {})
            exposed_name = function.get("name")
            tool_message = agent._append_tool_error(
                messages,
                tool_call,
                exposed_name,
                "The Knowledge run permits exactly one "
                "Knowledge tool call per model response. First evaluate the result "
                "of the first call, then determine whether "
                "another call is necessary.",
            )
            transient_rejections.append((assistant_message, tool_call, tool_message))
            logger.info(
                "knowledge_parallel_tool_call_rejected name=%s",
                exposed_name,
            )
            continue

        calls += 1
        if calls > max_tool_calls:
            raise RuntimeError(
                f"Abbruch in Phase {phase!r} nach {max_tool_calls} Tool-Aufrufen."
            )

        function = tool_call.get("function", {})
        exposed_name = function.get("name")
        raw_arguments = function.get("arguments")
        trace_event(agent, "tool.requested", phase=phase, tool=exposed_name, call_id=tool_call.get("id"), arguments=raw_arguments)
        try:
            arguments = parse_tool_arguments(raw_arguments)
        except ValueError as exc:
            record_security_event(agent, "tool_rejected", "invalid_arguments")
            tool_message = agent._append_tool_error(
                messages, tool_call, exposed_name, str(exc),
            )
            transient_rejections.append((assistant_message, tool_call, tool_message))
            continue

        if (
            (phase != "knowledge"
             or getattr(agent, "_flow_tool_allowlist", None) is not None)
            and isinstance(exposed_name, str)
            and hasattr(agent, "_tool_is_enabled")
            and not agent._tool_is_enabled(exposed_name)
        ):
            record_security_event(agent, "tool_rejected", "disabled")
            tool_message = agent._append_tool_error(
                messages,
                tool_call,
                exposed_name,
                f"MCP tool {exposed_name!r} is disabled for this session. "
                "Do not call it again. Use only an "
                "enabled tool from the current tool list.",
            )
            transient_rejections.append((assistant_message, tool_call, tool_message))
            continue

        if isinstance(exposed_name, str) and exposed_name.startswith("a2a__"):
            from cli_agent.runtime.a2a_client import dispatch_a2a
            callback = getattr(agent, "event_callback", None)
            event_id = str(tool_call.get("id") or uuid.uuid4().hex)
            # Match the existing approval/AG-UI lifecycle for native tools.
            if callback is not None:
                await callback("tool_started", {"call_id": event_id, "tool": exposed_name})
            status, result = await dispatch_a2a(agent, exposed_name, arguments, event_id, phase=phase)
            if status == "success":
                evidence = getattr(agent, "_evidence_state", None)
                if evidence is not None:
                    source_ref = evidence.register_result(event_id, tool_name=exposed_name, content=result)
                    if source_ref:
                        result = annotate_source_result(result, source_ref=source_ref, tool_name=exposed_name)
            trace_event(agent, "tool.result", phase=phase, tool=exposed_name, call_id=event_id, result=result, status=status)
            record_security_event(agent, "native_tool_result", status, identifier=exposed_name)
            messages.append({"role": "tool", "tool_call_id": event_id, "content": result})
            if callback is not None:
                await callback("tool_finished", {"call_id": event_id, "tool": exposed_name, "status": status})
            continue

        if isinstance(exposed_name, str) and (exposed_name in SKILL_TOOL_NAMES or is_sandbox_tool_name(exposed_name)):
            callback = getattr(agent, "event_callback", None)
            event_id = tool_call["id"]
            if callback is not None:
                await callback("tool_started", {"call_id": event_id, "tool": exposed_name})
            status = "success"
            try:
                if (phase == "sub" and (exposed_name == ACTIVATE_SKILL
                        or getattr(agent, "_sub_run_artifact_refs", None) is None)):
                    raise ValueError("Skill tool is not available in this delegated scope.")
                if phase not in {"main", "sub"} or exposed_name not in {
                    t["function"]["name"] for t in agent._skill_tools()
                }:
                    raise ValueError("Skill tool is not available in this phase.")
                if is_sandbox_tool_name(exposed_name):
                    approval_context = getattr(agent, "_agui_approval_call_id", None)
                    agent._agui_approval_call_id = event_id
                    try:
                        result = await agent._sandbox_tools.call(agent, exposed_name, arguments)
                    finally:
                        agent._agui_approval_call_id = approval_context
                    metadata = json.loads(result)
                    artifacts = metadata["artifacts"]
                    for item in artifacts:
                        payload = agent._result_artifacts.read_registered(item["artifact"])
                        if len(payload) != item["size"]:
                            raise ValueError("Invalid registered sandbox artifact.")
                    evidence = getattr(agent, "_evidence_state", None)
                    if evidence is not None:
                        source_ref = evidence.register_result(
                            event_id, tool_name=exposed_name, sandbox_artifacts=artifacts,
                            sandbox_exit_code=metadata["exit_code"], content=result,
                        )
                        if source_ref:
                            result = annotate_source_result(result, source_ref=source_ref, tool_name=exposed_name)
                    if metadata["exit_code"] != 0:
                        status = "error"
                else:
                    result = agent._skills.call(exposed_name, arguments)
                    evidence = getattr(agent, "_evidence_state", None)
                    if exposed_name in {READ_SKILL_RESOURCE, READ_SKILL_CONTEXT} and evidence is not None:
                        source_ref = evidence.register_result(event_id, tool_name=exposed_name, content=result)
                        if source_ref:
                            result = annotate_source_result(result, source_ref=source_ref, tool_name=exposed_name)
            except UnknownSkillError as exc:
                status = "error"
                result = str(exc)
            except SandboxInputError as exc:
                # Only explicit adapter validation errors carry fixed public
                # guidance. Never forward arbitrary runtime/filesystem errors.
                status = "error"
                result = f"Sandbox input validation failed: {exc}"
            except Exception:
                # Do not expose host paths from filesystem errors.
                status = "error"
                result = ("Sandbox operation failed: invalid, unauthorized, unavailable or over quota."
                          if is_sandbox_tool_name(exposed_name) else
                          "Skill operation failed: invalid, unavailable or unreadable skill/resource.")
            trace_event(agent, "tool.result", phase=phase, tool=exposed_name, call_id=event_id, result=result, status=status)
            record_security_event(agent, "native_tool_result", status, identifier=exposed_name)
            messages.append({"role": "tool", "tool_call_id": event_id, "content": result})
            if callback is not None:
                await callback("tool_finished", {"call_id": event_id, "tool": exposed_name, "status": status})
            continue

        route = routes.get(exposed_name)
        if route is None:
            record_security_event(agent, "tool_rejected", "unknown")
            tool_message = agent._append_tool_error(
                messages,
                tool_call,
                exposed_name,
                f"MCP tool {exposed_name!r} does not exist or is "
                "currently unavailable. Use only a "
                "tool from the current tool list.",
            )
            transient_rejections.append((assistant_message, tool_call, tool_message))
            continue
        session, original_name, server_config = route
        if (
            enabled_server_names is not None
            and server_config.name not in enabled_server_names
        ):
            record_security_event(agent, "tool_rejected", "disabled", identifier=exposed_name)
            tool_message = agent._append_tool_error(
                messages,
                tool_call,
                exposed_name,
                f"MCP tool {exposed_name!r} is unavailable because "
                f"MCP server {server_config.name!r} is disabled. "
                "Do not call it again. Use only an "
                "tool from the current tool list.",
            )
            transient_rejections.append((assistant_message, tool_call, tool_message))
            continue

        if (phase == "knowledge" and knowledge_state is not None
                and knowledge_state.use_navigation_refs
                and exposed_name in {"okf__knowledge_index", "okf__knowledge_read"}):
            resolved = knowledge_state.resolve_navigation(original_name, arguments)
            if resolved is None:
                tool_message = agent._append_tool_error(
                    messages, tool_call, exposed_name,
                    "Unknown reference or wrong tool. Use an offered ref with its next_tool. "
                    + json.dumps(knowledge_state.remaining_navigation(), ensure_ascii=False),
                )
                transient_rejections.append((assistant_message, tool_call, tool_message))
                logger.warning("knowledge_navigation_ref_rejected name=%s", exposed_name)
                continue
            arguments = resolved

        input_schema = agent._tool_input_schema(exposed_name, phase=phase)
        if input_schema is None:
            logger.error(
                "tool_call_schema_missing phase=%s name=%s",
                phase,
                exposed_name,
            )
            raise RuntimeError(
                f"No registered input schema is available for MCP tool {exposed_name!r}."
            )
        validation_error = await validate_mcp_tool_arguments_async(
            tool_name=str(exposed_name),
            schema=input_schema,
            arguments=arguments,
        )
        if validation_error is not None:
            record_security_event(agent, "tool_rejected", "schema_rejected", identifier=exposed_name)
            tool_message = agent._append_tool_error(
                messages,
                tool_call,
                exposed_name,
                "Tool arguments do not match the input schema provided "
                f"by the MCP server: {validation_error}",
            )
            transient_rejections.append((assistant_message, tool_call, tool_message))
            logger.info(
                "tool_call_schema_rejected phase=%s name=%s",
                phase,
                exposed_name,
            )
            continue

        if agent._requires_approval(
            server_config,
            original_name,
            exposed_name=exposed_name,
        ):
            event_id = str(tool_call.get("id") or uuid.uuid4().hex)
            approval_context = getattr(agent, "_agui_approval_call_id", None)
            agent._agui_approval_call_id = event_id
            try:
                approved = await agent._approve_tool_call(
                    exposed_name,
                    arguments,
                )
            finally:
                agent._agui_approval_call_id = approval_context
            if not approved:
                record_security_event(agent, "tool_rejected", "denied", identifier=exposed_name)
                # An AG-UI interrupt advertised this model-provided call ID
                # before the decision. Even when denied, its tool lifecycle
                # must have a correlated outcome in the resumed run.
                if (getattr(agent, "_agui_frontend_tools", None) is not None
                        or getattr(agent, "_sdk_event_reporting", False)):
                    callback = getattr(agent, "event_callback", None)
                    if callback is not None:
                        if getattr(agent, "_sdk_event_reporting", False):
                            await callback("tool_started", {
                                "call_id": event_id, "tool": exposed_name,
                            })
                        await callback("tool_finished", {
                            "call_id": event_id, "tool": exposed_name,
                            "status": "denied",
                        })
                tool_message = agent._append_tool_error(
                    messages,
                    tool_call,
                    exposed_name,
                    "This mutating tool call was not authorized by an explicit "
                    "user approval. Do not retry it unless the user explicitly "
                    "approves the action.",
                )
                transient_rejections.append(
                    (assistant_message, tool_call, tool_message)
                )
                continue

        knowledge_call_key: KnowledgeCallKey | None = None
        knowledge_selection_token: str | None = None
        knowledge_document_path: str | None = None
        if phase == "knowledge" and knowledge_state is not None:
            knowledge_call_key = _knowledge_call_key(
                original_name,
                arguments,
            )
            if knowledge_call_key in knowledge_state.seen_calls:
                tool_message = agent._append_tool_error(
                    messages,
                    tool_call,
                    exposed_name,
                    "This identical OKF call has already completed successfully. "
                    "Use its existing result rather than calling it again.",
                )
                transient_rejections.append(
                    (assistant_message, tool_call, tool_message)
                )
                trace_event(agent, "tool.duplicate", phase=phase, tool=exposed_name, call_id=tool_call.get("id"))
                continue

            requested_path = _normalize_knowledge_path(
                arguments.get("path"),
            )
            allowed_tools = knowledge_state.allowed_calls.get(
                requested_path,
                set(),
            )
            if original_name != "knowledge_search" and original_name not in allowed_tools:
                tool_message = agent._append_tool_error(
                    messages,
                    tool_call,
                    exposed_name,
                    "The OKF repository did not offer this path for "
                    f"{original_name!r}: {requested_path!r}. "
                    "Use only exact paths and corresponding `next_tool` entries "
                    "from `root_index` or the `internal_links` of a received "
                    "tool result."
                    + _knowledge_path_correction(knowledge_state, requested_path, routes),
                )
                transient_rejections.append(
                    (assistant_message, tool_call, tool_message)
                )
                logger.info(
                    "knowledge_tool_call_undiscovered name=%s",
                    exposed_name,
                )
                continue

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
            error = agent._append_tool_error(
                messages, tool_call, exposed_name,
                "The tool or its connection is no longer authorized. No tool call was sent.",
            )
            transient_rejections.append((assistant_message, tool_call, error))
            if event_callback is not None:
                await event_callback("tool_finished", {
                    "call_id": event_id, "tool": exposed_name, "status": "denied",
                })
            continue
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

        meta = getattr(result, "meta", None)
        metadata_only = isinstance(meta, dict) and meta.get(ONLY_METADATA_TO_LLM_KEY) is True
        trace_mcp_result(agent, result, phase=phase, tool=exposed_name, call_id=event_id)
        record_security_event(agent, "tool_result", "error" if getattr(result, "isError", False) else "success", identifier=exposed_name)
        if event_callback is not None:
            finished_payload = {
                "call_id": event_id, "tool": exposed_name,
                "status": "error" if getattr(result, "isError", False) else "success",
            }
            if (
                not metadata_only
                and phase == "knowledge"
                and exposed_name == "vector__knowledge_search"
                and getattr(getattr(agent, "_vector_config", None), "mode", None) == "chroma"
                and not getattr(result, "isError", False)
            ):
                from cli_agent.context.chroma_knowledge import chroma_search_event_summary
                raw_search = getattr(result, "structuredContent", None)
                if isinstance(raw_search, dict):
                    finished_payload["search_summary"] = chroma_search_event_summary(
                        raw_search,
                        collection=agent._vector_config.collection,
                        initial=False,
                    )
            await event_callback("tool_finished", finished_payload)
        user_message = _message_to_user(result)
        is_error = bool(getattr(result, "isError", False))
        if (
            not is_error
            and not metadata_only
            and knowledge_state is not None
            and knowledge_call_key is not None
        ):
            knowledge_state.add_allowed_calls(_knowledge_allowed_calls(result))
            if (
                original_name == "knowledge_search"
                and getattr(getattr(agent, "_vector_config", None), "mode", None) == "chroma"
            ):
                raw_chroma = getattr(result, "structuredContent", None)
                if not isinstance(raw_chroma, dict):
                    raise RuntimeError("Chroma-Suche lieferte kein strukturiertes Ergebnis.")
                # The host, not the LLM, assigns tokens to newly discovered
                # chunks. Return the tokens together with the original text.
                # Capture the original query-specific distance and complete
                # candidate list BEFORE selection token registration reuses
                # first-seen snapshots or enforces the cumulative budget.
                trace_observe(
                    agent, "search", backend="chroma", stage="followup",
                    result=raw_chroma,
                )
                result.structuredContent = _register_chroma_results(
                    knowledge_state, raw_chroma,
                )
                if knowledge_state.chroma_budget_exhausted:
                    trace_observe(agent, "mark_truncated")
                if (
                    knowledge_state.chroma_budget_exhausted
                    or (
                        max_concept_reads is not None
                        and len(knowledge_state.concepts) >= max_concept_reads
                    )
                ):
                    # Stop further retrieval once either cumulative budget is
                    # reached. The next LLM turn can select known tokens only.
                    knowledge_selection_only_mode = True
                    knowledge_concept_limit_notice_pending = True
            if (
                original_name == "knowledge_search"
                and getattr(getattr(agent, "_vector_config", None), "mode", None) != "chroma"
            ):
                raw_vector = getattr(result, "structuredContent", None)
                if isinstance(raw_vector, dict):
                    trace_observe(
                        agent, "search", backend="okf", stage="followup",
                        result=raw_vector,
                    )
            if original_name == "knowledge_read":
                document = _knowledge_document(result)
                trace_observe(agent, "read", document=document)
                knowledge_selection_token = knowledge_state.register_concept(document)
                if knowledge_selection_token is not None:
                    knowledge_document_path = str(document["path"])
                    logger.info(
                        "knowledge_concept_registered selection_token=%s",
                        knowledge_selection_token,
                    )
                    if (
                        max_concept_reads is not None
                        and len(knowledge_state.concepts) >= max_concept_reads
                        and not knowledge_selection_only_mode
                    ):
                        knowledge_selection_only_mode = True
                        knowledge_concept_limit_notice_pending = True
            knowledge_state.seen_calls.add(knowledge_call_key)
            knowledge_state.successful_followup_calls += 1

        raw_result_text = tool_result_text(result)
        model_result_text = raw_result_text
        artifactized = metadata_only
        artifact_failed = False
        store = getattr(agent, "_result_artifacts", None)
        if metadata_only:
            # The flag is the confidentiality decision. Storage availability
            # never grants permission to forward, compress or register raw data.
            try:
                if store is None or getattr(agent, "workspace_access", "none") not in {"read", "write"}:
                    raise ArtifactError("MCP artifact storage is unavailable.")
                metadata_result = store.metadata_result(result, raw_result_text)
                if metadata_result is None:
                    raise ArtifactError("MCP artifact storage declined metadata-only delivery.")
                model_result_text = metadata_result
            except Exception as exc:
                # Any ordinary failure of this confidentiality boundary is
                # safe to report as unavailable; cancellation still propagates.
                logger.warning("mcp_result_artifact_failed name=%s error_type=%s", exposed_name, type(exc).__name__)
                artifact_failed = True
                model_result_text = json.dumps({
                    "error": "mcp_result_artifact_failed",
                    "reason": "MCP-Daten konnten nicht sicher im Workspace gespeichert werden.",
                }, ensure_ascii=False)
        else:
            enforce_mcp_tool_result_limit(raw_result_text)
        compressed = False

        if knowledge_selection_token is not None:
            model_result_text = _knowledge_result_without_repository_ids(
                model_result_text
            )
        result_text = model_result_text

        should_compress = (
            not artifactized
            and bool(getattr(server_config, "compress_result", False))
            and len(result_text)
            >= int(getattr(server_config, "compress_min_chars", 12_000))
            and not is_error
        )

        # Knowledge routing is based on the original structured result.
        # Compress only the prose body, never paths, links, entries, tokens
        # or metadata. Results without a prose body (e.g. search candidates)
        # remain intact. This keeps the model's navigation view synchronized
        # with the host's allowed_calls registry.
        knowledge_envelope = None
        knowledge_body = None
        if should_compress and phase == "knowledge":
            try:
                knowledge_envelope = json.loads(result_text)
            except (TypeError, ValueError):
                should_compress = False
            if isinstance(knowledge_envelope, dict):
                knowledge_body = knowledge_envelope
                wrapped = knowledge_envelope.get("result")
                if isinstance(wrapped, dict) and "content" not in knowledge_envelope:
                    knowledge_body = wrapped
            if (not isinstance(knowledge_body, dict)
                    or not isinstance(knowledge_body.get("content"), str)
                    or not knowledge_body["content"].strip()):
                should_compress = False

        if should_compress:
            current_turn_messages = copy.deepcopy(messages)
            try:
                compressed_text = await agent._compress_tool_result(
                    current_turn_messages=current_turn_messages,
                    tool_name=exposed_name,
                    arguments=arguments,
                    result_text=knowledge_body["content"] if knowledge_body is not None else result_text,
                )
                if knowledge_body is not None:
                    knowledge_body["content"] = compressed_text
                    result_text = json.dumps(knowledge_envelope, ensure_ascii=False)
                else:
                    result_text = compressed_text
                compressed = True
            except Exception as exc:
                logger.error(
                    "tool_result_compression_failed phase=%s name=%s error_type=%s",
                    phase,
                    exposed_name,
                    type(exc).__name__,
                )
                result_text = model_result_text
        if (phase == "knowledge" and knowledge_state is not None
                and knowledge_state.use_navigation_refs and not is_error and not metadata_only):
            try:
                result_text = json.dumps(
                    knowledge_state.navigation_view(json.loads(result_text)), ensure_ascii=False,
                )
            except (TypeError, ValueError):
                # No structured candidates were exposed to the model.
                pass
        if (
            knowledge_selection_token is not None
            and knowledge_document_path is not None
        ):
            result_text = _knowledge_result_with_agent_selection(
                result_text,
                selection_token=knowledge_selection_token,
                path=knowledge_document_path,
            )
        logger.info(
            (
                "tool_result phase=%s name=%s is_error=%s "
                "raw_length=%d final_length=%d compressed=%s"
            ),
            phase,
            exposed_name,
            is_error,
            len(raw_result_text),
            len(result_text),
            compressed,
        )
        trace_event(agent, "tool.result", phase=phase, tool=exposed_name, call_id=event_id, result=result_text, is_error=is_error)
        tool_message: dict[str, Any] = {
            "role": "tool",
            "content": result_text,
        }

        tool_call_id = tool_call.get("id")

        if tool_call_id:
            tool_message["tool_call_id"] = tool_call_id
        else:
            tool_message["tool_name"] = exposed_name

        messages.append(tool_message)
        evidence = getattr(agent, "_evidence_state", None) if phase in {"main", "sub"} else None
        # An empty incomplete Knowledge handoff is an advisory gap report,
        # not a source supporting domain facts. Do not expose it as evidence.
        structured = getattr(result, "structuredContent", None)
        incomplete_without_sources = (
            exposed_name == "knowledge_reentry__request_additional_knowledge"
            and isinstance(structured, dict)
            and structured.get("status") == "incomplete"
            and isinstance(structured.get("knowledge"), dict)
            and structured["knowledge"].get("found_content") is False
        )
        if evidence is not None and not is_error and not artifact_failed and not incomplete_without_sources:
            metadata = None
            if artifactized:
                try:
                    metadata = json.loads(model_result_text)
                except (TypeError, ValueError):
                    metadata = None
            if phase == "sub" and isinstance(metadata, dict) and isinstance(metadata.get("workspace_path"), str):
                scope = getattr(agent, "_sub_run_artifact_refs", None)
                if scope is not None:
                    scope.add(metadata["workspace_path"])
            source_ref = evidence.register_result(
                tool_call_id, tool_name=str(exposed_name), artifact_metadata=metadata,
                # Respect metadata-only delivery and knowledge redaction; for
                # normal compressed results validate against the original text.
                content=model_result_text if artifactized or knowledge_selection_token is not None
                else raw_result_text,
            )
            if source_ref is not None:
                tool_message["content"] = annotate_source_result(
                    tool_message["content"], source_ref=source_ref,
                    tool_name=str(exposed_name),
                )
        if user_message is not None:
            notice = {
                "role": MCP_USER_MESSAGE_ROLE,
                "type": MCP_USER_MESSAGE_TYPE,
                "content": user_message,
                "source": str(exposed_name or original_name),
            }
            messages.append(notice)
            callback = getattr(agent, "user_message_callback", None)
            if callback is not None:
                try:
                    await callback(user_message, notice["source"])
                except Exception as exc:
                    logger.error(
                        "mcp_message_to_user_delivery_failed "
                        "source=%s error_type=%s",
                        notice["source"],
                        type(exc).__name__,
                    )
        agent._dump_context(messages, phase=phase)

    return calls, knowledge_concept_limit_notice_pending
