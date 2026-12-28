"""Legacy OKF/Chroma tool admission, result registration and retrieval limits.

The generic executor deliberately does not know how a repository navigates or
selects documents. The Knowledge phase still applies its existing restrictions.
"""
from __future__ import annotations

import json
import logging
import posixpath
from dataclasses import dataclass

from cli_agent.context.agent_knowledge import (
    KnowledgeCallKey,
    _KnowledgeRunState,
    _knowledge_allowed_calls,
    _knowledge_call_key,
    _knowledge_document,
    _normalize_knowledge_path,
    _register_chroma_results,
)
from cli_agent.runtime.debug_trace import trace_event
from cli_agent.runtime.knowledge_trace import trace_observe
from cli_agent.state.agent_types import ToolRoute

# Keep the established tool-execution log channel across the split.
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


@dataclass
class KnowledgeToolBatch:
    """Track only per-batch retrieval state; policy remains phase-specific."""

    state: _KnowledgeRunState | None
    max_concept_reads: int | None
    selection_only: bool
    limit_notice_pending: bool = False
    generic: object | None = None

    def resolve_arguments(self, call, original_name, arguments):
        state = self.state
        if (call.phase == "knowledge" and state is not None
                and state.use_navigation_refs
                and call.name in {"okf__knowledge_index", "okf__knowledge_read"}):
            resolved = state.resolve_navigation(original_name, arguments)
            if resolved is None:
                call.reject(
                    "Unknown reference or wrong tool. Use an offered ref with its next_tool. "
                    + json.dumps(state.remaining_navigation(), ensure_ascii=False),
                )
                logger.warning("knowledge_navigation_ref_rejected name=%s", call.name)
            return resolved
        return arguments

    def admit(self, call, original_name, arguments, routes) -> tuple[bool, KnowledgeCallKey | None]:
        """Run the same post-approval duplicate/path checks before dispatch."""
        state = self.state
        if call.phase != "knowledge" or state is None:
            return True, None
        key = _knowledge_call_key(original_name, arguments)
        if key in state.seen_calls:
            call.reject(
                "This identical OKF call has already completed successfully. "
                "Use its existing result rather than calling it again.",
            )
            trace_event(call.agent, "tool.duplicate", phase=call.phase,
                        tool=call.name, call_id=call.tool_call.get("id"))
            return False, None

        requested_path = _normalize_knowledge_path(arguments.get("path"))
        allowed_tools = state.allowed_calls.get(requested_path, set())
        if original_name != "knowledge_search" and original_name not in allowed_tools:
            call.reject(
                "The OKF repository did not offer this path for "
                f"{original_name!r}: {requested_path!r}. "
                "Use only exact paths and corresponding `next_tool` entries "
                "from `root_index` or the `internal_links` of a received "
                "tool result."
                + _knowledge_path_correction(state, requested_path, routes),
            )
            logger.info("knowledge_tool_call_undiscovered name=%s", call.name)
            return False, None
        return True, key

    def register_result(self, agent, original_name, result, key, *, metadata_only, is_error):
        """Register successful visible retrievals, never metadata-only content."""
        state = self.state
        if is_error or metadata_only or state is None or key is None:
            return None, None
        state.add_allowed_calls(_knowledge_allowed_calls(result))
        token = path = None
        if original_name == "knowledge_search":
            self._register_search(agent, result)
        if original_name == "knowledge_read":
            document = _knowledge_document(result)
            trace_observe(agent, "read", document=document)
            token = state.register_concept(document)
            if token is not None:
                path = str(document["path"])
                logger.info("knowledge_concept_registered selection_token=%s", token)
                if self._concept_limit_reached() and not self.selection_only:
                    self._limit_selection()
        state.seen_calls.add(key)
        state.successful_followup_calls += 1
        return token, path

    def _concept_limit_reached(self):
        return self.max_concept_reads is not None and len(self.state.concepts) >= self.max_concept_reads

    def _limit_selection(self):
        self.selection_only = True
        self.limit_notice_pending = True

    def _register_search(self, agent, result):
        state = self.state
        if getattr(getattr(agent, "_vector_config", None), "mode", None) == "chroma":
            raw_chroma = getattr(result, "structuredContent", None)
            if not isinstance(raw_chroma, dict):
                raise RuntimeError("Chroma-Suche lieferte kein strukturiertes Ergebnis.")
            # Record the query-specific candidate list before reusing snapshots
            # or enforcing the cumulative selection budget.
            trace_observe(agent, "search", backend="chroma", stage="followup", result=raw_chroma)
            result.structuredContent = _register_chroma_results(state, raw_chroma)
            if state.chroma_budget_exhausted:
                trace_observe(agent, "mark_truncated")
            if state.chroma_budget_exhausted or self._concept_limit_reached():
                self._limit_selection()
        else:
            raw_vector = getattr(result, "structuredContent", None)
            if isinstance(raw_vector, dict):
                trace_observe(agent, "search", backend="okf", stage="followup", result=raw_vector)
