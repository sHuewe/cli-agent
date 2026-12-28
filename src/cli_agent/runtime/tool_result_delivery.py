"""Project raw, authorized MCP returns into model-visible and evidence data.

Metadata-only delivery is fail-closed. Raw snapshots never escape via a
compression fallback or evidence registration when metadata-only is requested.
"""
from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass
from typing import Any

from cli_agent.context.agent_knowledge import (
    _knowledge_result_with_agent_selection,
    _knowledge_result_without_repository_ids,
    tool_result_text,
)
from cli_agent.native.tool_results import record_tool_result
from cli_agent.runtime.debug_trace import trace_event, trace_mcp_result
from cli_agent.security.audit import record_security_event
from cli_agent.security.mcp_limits import enforce_mcp_tool_result_limit
from cli_agent.security.mcp_result_artifacts import ArtifactError, ONLY_METADATA_TO_LLM_KEY
from cli_agent.state.message_visibility import (
    CLI_AGENT_MESSAGE_TO_USER_META_KEY,
    MCP_USER_MESSAGE_ROLE,
    MCP_USER_MESSAGE_TYPE,
)
from cli_agent.state.product_sources import product_result_metadata

# Keep the established tool-execution log channel across the split.
logger = logging.getLogger("cli_agent.runtime.agent_tool_calls")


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


async def _report_mcp_result(agent, phase, exposed_name, event_id, event_callback, result):
    """Report the raw transport outcome before model projection."""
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
    return metadata_only


def _metadata_projection(agent, exposed_name, result, raw_result_text):
    """Return safe metadata or a safe error, never the raw text."""
    store = getattr(agent, "_result_artifacts", None)
    try:
        if store is None or getattr(agent, "workspace_access", "none") not in {"read", "write"}:
            raise ArtifactError("MCP artifact storage is unavailable.")
        metadata_result = store.metadata_result(result, raw_result_text)
        if metadata_result is None:
            raise ArtifactError("MCP artifact storage declined metadata-only delivery.")
        return metadata_result, False
    except Exception as exc:
        # Ordinary failures are safe to report as unavailable; cancellation propagates.
        logger.warning("mcp_result_artifact_failed name=%s error_type=%s",
                       exposed_name, type(exc).__name__)
        return json.dumps({
            "error": "mcp_result_artifact_failed",
            "reason": "MCP-Daten konnten nicht sicher im Workspace gespeichert werden.",
        }, ensure_ascii=False), True


async def _compress_result(agent, *, phase, messages, exposed_name, arguments,
                           server_config, model_result_text, metadata_only, is_error):
    """Compress only eligible content. Keep the uncompressed authorized snapshot."""
    result_text = model_result_text
    compressed = False
    should_compress = (
        not metadata_only
        # Named Knowledge selects exactly the delivered source text. A
        # model-generated compression would itself become a cited snapshot.
        and not (phase == "knowledge" and getattr(agent, "_knowledge_config", None) is not None)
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
    return result_text, compressed


@dataclass(frozen=True)
class _ResultProjection:
    raw: str
    model: str
    visible: str
    compressed: bool
    artifact_failed: bool


async def _project_result(agent, *, phase, messages, exposed_name, arguments,
                          server_config, result, metadata_only, is_error,
                          knowledge_state, knowledge_selection_token, knowledge_document_path):
    raw_result_text = tool_result_text(result)
    if metadata_only:
        # Storage availability never grants permission to forward, compress
        # or register the raw data.
        model_result_text, artifact_failed = _metadata_projection(agent, exposed_name, result, raw_result_text)
    else:
        enforce_mcp_tool_result_limit(raw_result_text)
        model_result_text, artifact_failed = raw_result_text, False
    if knowledge_selection_token is not None:
        model_result_text = _knowledge_result_without_repository_ids(model_result_text)
    result_text, compressed = await _compress_result(
        agent, phase=phase, messages=messages, exposed_name=exposed_name,
        arguments=arguments, server_config=server_config, model_result_text=model_result_text,
        metadata_only=metadata_only, is_error=is_error,
    )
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
    return _ResultProjection(raw_result_text, model_result_text, result_text, compressed, artifact_failed)


def _knowledge_reentry_snapshot(result):
    """Only selected, host-assembled source records can support an evidence.

    Summary, coverage, reason and open questions remain in the tool's visible
    response. They are model assessments, not independently retrieved text.
    This also excludes duplicate/limited/empty successful responses.
    """
    envelope = getattr(result, "structuredContent", None)
    if not isinstance(envelope, dict) or envelope.get("status") not in {"ok", "incomplete"}:
        return None
    knowledge = envelope.get("knowledge")
    if not isinstance(knowledge, dict) or knowledge.get("found_content") is not True:
        return None
    records = knowledge.get("content")
    if not isinstance(records, list) or not records or any(
        not isinstance(record, dict) or not isinstance(record.get("content"), str)
        or not record["content"].strip() for record in records
    ):
        return None
    return json.dumps({"knowledge": {"content": records}}, ensure_ascii=False)


def _record_result_source(agent, *, phase, result, exposed_name, tool_message,
                          projection, metadata_only, is_error, knowledge_selection_token):
    evidence = getattr(agent, "_evidence_state", None) if phase in {"main", "sub"} else None
    snapshot = projection.model if metadata_only or knowledge_selection_token is not None else projection.raw
    if exposed_name == "knowledge_reentry__request_additional_knowledge":
        # Metadata-only responses must never acquire a raw source snapshot.
        snapshot = None if metadata_only else _knowledge_reentry_snapshot(result)
    if evidence is not None and not is_error and not projection.artifact_failed and snapshot is not None:
        metadata = None
        if metadata_only:
            try:
                metadata = json.loads(projection.model)
            except (TypeError, ValueError):
                metadata = None
        if phase == "sub" and isinstance(metadata, dict) and isinstance(metadata.get("workspace_path"), str):
            scope = getattr(agent, "_sub_run_artifact_refs", None)
            if scope is not None:
                scope.add(metadata["workspace_path"])
        record_tool_result(
            agent, tool_message, str(exposed_name), source=True,
            attributes=product_result_metadata(artifact_metadata=metadata),
            # Preserve the actual authorized snapshot, not an abbreviation.
            snapshot=snapshot,
        )
    elif is_error or projection.artifact_failed:
        record_tool_result(agent, tool_message, str(exposed_name), success=False)


async def _deliver_user_message(agent, messages, exposed_name, original_name, user_message):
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


async def deliver_mcp_result(call, route, arguments, result, event_id, event_callback, *,
                             knowledge_batch, knowledge_call_key):
    """Append the projected return, stage evidence, and deliver any user notice."""
    agent, phase, messages, exposed_name = call.agent, call.phase, call.messages, call.name
    _, original_name, server_config = route
    metadata_only = await _report_mcp_result(agent, phase, exposed_name, event_id, event_callback, result)
    user_message = _message_to_user(result)
    is_error = bool(getattr(result, "isError", False))
    selection_token, document_path = knowledge_batch.register_result(
        agent, original_name, result, knowledge_call_key, metadata_only=metadata_only, is_error=is_error,
    )
    projection = await _project_result(
        agent, phase=phase, messages=messages, exposed_name=exposed_name, arguments=arguments,
        server_config=server_config, result=result, metadata_only=metadata_only, is_error=is_error,
        knowledge_state=knowledge_batch.state, knowledge_selection_token=selection_token,
        knowledge_document_path=document_path,
    )
    logger.info(
        "tool_result phase=%s name=%s is_error=%s raw_length=%d final_length=%d compressed=%s",
        phase, exposed_name, is_error, len(projection.raw), len(projection.visible), projection.compressed,
    )
    visible = projection.visible
    if knowledge_batch.generic is not None:
        visible = knowledge_batch.generic.project(
            exposed_name, visible, success=not is_error and not projection.artifact_failed,
        )
    trace_event(agent, "tool.result", phase=phase, tool=exposed_name, call_id=event_id,
                result=visible, is_error=is_error)
    tool_message = {"role": "tool", "content": visible}
    tool_call_id = call.tool_call.get("id")
    if tool_call_id:
        tool_message["tool_call_id"] = tool_call_id
    else:
        tool_message["tool_name"] = exposed_name
    messages.append(tool_message)
    _record_result_source(
        agent, phase=phase, result=result, exposed_name=exposed_name, tool_message=tool_message,
        projection=projection, metadata_only=metadata_only, is_error=is_error,
        knowledge_selection_token=selection_token,
    )
    await _deliver_user_message(agent, messages, exposed_name, original_name, user_message)
