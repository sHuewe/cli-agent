"""Private transport for authorized native tool returns, not a source registry.

Original (possibly compressed out of the model projection) snapshots live
only on the current evidence session until the capability consumes them.
Neither client-supplied message metadata nor raw tool text can authorize one.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass

from pydantic_ai import ToolFailed, ToolReturn
from pydantic_ai.messages import ToolReturnPart

from cli_agent.evidence.capability import TrustedToolResult

_OUTCOME = "native_tool_outcome"
_MAX_PENDING_BYTES = 16 * 1024 * 1024


@dataclass
class _PendingResult:
    name: str
    visible: str
    source: TrustedToolResult


def record_tool_result(owner, message, name, *, success=True, source=False,
                       snapshot=None, attributes=None):
    """Attach effect status and stage optional verified source data."""
    if not success:
        message.setdefault("_meta", {})[_OUTCOME] = "failed"
    state = getattr(owner, "_evidence_state", None)
    call_id = message.get("tool_call_id")
    if not (state is not None and success and source and isinstance(call_id, str)
            and call_id and len(call_id) <= 128):
        return
    pending = getattr(state, "_pending_native_results", None)
    if pending is None:
        pending = state._pending_native_results = {}
    if call_id in pending or call_id in getattr(state, "tool_results", {}):
        return
    # Do not keep a second unbounded copy of backend data pending projection.
    used = sum(len(item.source.snapshot.encode("utf-8"))
               for item in pending.values() if item.source.snapshot is not None)
    if not isinstance(snapshot, str) or used + len(snapshot.encode("utf-8")) > _MAX_PENDING_BYTES:
        snapshot = None
    pending[call_id] = _PendingResult(
        name, message["content"], TrustedToolResult(call_id, snapshot, copy.deepcopy(attributes or {})),
    )


def take_trusted_tool_result(state, part: ToolReturnPart):
    """Match the actual admitted result, then consume its one-time snapshot."""
    pending = getattr(state, "_pending_native_results", {})
    item = pending.get(part.tool_call_id)
    if (item is None or part.outcome != "success" or part.tool_name != item.name
            or part.content != item.visible):
        return None
    del pending[part.tool_call_id]
    return item.source


def _native_metadata(state, call_id):
    pending = getattr(state, "_pending_native_results", {})
    item = pending.get(call_id)
    if item is not None:
        # Metadata is never used as authority: the resolver matches the
        # server-owned pending return. Do not copy raw snapshots to history.
        return {"evidence_source": {"result_id": call_id, **copy.deepcopy(item.source.attributes)}}
    return None


def tool_return_part(message, name, *, trusted=False, state=None):
    """Translate a canonical message, not client-supplied outcome metadata."""
    outcome = "success"
    if trusted and message.get("_meta", {}).get(_OUTCOME) == "failed":
        outcome = "failed"
    return ToolReturnPart(name, str(message.get("content") or ""), message["tool_call_id"],
                          outcome=outcome, metadata=_native_metadata(state, message["tool_call_id"]) if trusted else None)


def deferred_tool_result(message, state=None):
    """Native external result; failures must not be successful ToolReturnParts."""
    content = message.get("content", "")
    if message.get("_meta", {}).get(_OUTCOME) == "failed":
        return ToolFailed(content)
    return ToolReturn(return_value=content, metadata=_native_metadata(state, message.get("tool_call_id")))


def clear_pending_tool_results(state):
    getattr(state, "_pending_native_results", {}).clear()
