"""Product phase runner and effect dispatcher.

Owns the product-specific rules that wrap the native Pydantic AI graph:
batch reservation, evidence/plan/sub-run/publish dispatch, knowledge
finalization and tool-call budgets. The native graph (ProductPhase in
native/runtime.py) owns the model/tool iteration itself.
"""

from __future__ import annotations

import copy
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from cli_agent.runtime.debug_trace import trace_event
from cli_agent.runtime.agent_tool_calls import process_tool_calls
from cli_agent.runtime.knowledge_diagnostics import knowledge_stage
from cli_agent.runtime.agent_prompts import KNOWLEDGE_FINALIZATION_GUIDANCE
from cli_agent.state.sub_runs import START_SUB_RUN, execute_sub_run
from cli_agent.state.evidence_state import EvidenceError
from cli_agent.state.evidence_tools import (
    PLAN_TOOL_NAME, ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME,
    REMOVE_EVIDENCE_TOOL_NAME, EvidenceInputError, EvidenceValidationRejected,
)
from cli_agent.state.evidence_cleanup import note_plan_update
from cli_agent.platform.artifact_publication import PUBLISH_TOOL_NAME, register_artifact
from cli_agent.platform.telemetry import traced_model_loop

logger = logging.getLogger("cli_agent.runtime.product_phase")


def _assign_tool_call_ids(
    message: dict[str, Any],
    previous_messages: list[dict[str, Any]],
    *,
    reserved_ids: set[str] | None = None,
) -> None:
    """Give id-less provider calls stable per-run IDs before execution.

    Source IDs must identify a single assistant call, even when a provider
    omits IDs or accidentally reuses one from a previous response.
    """
    tool_calls = message.get("tool_calls")
    if not isinstance(tool_calls, list):
        return
    used_ids = {
        call["id"]
        for prior in previous_messages
        if prior.get("role") == "assistant"
        for call in prior.get("tool_calls", [])
        if isinstance(call, dict)
        and isinstance(call.get("id"), str)
        and call["id"]
    }
    used_ids.update(
        prior["tool_call_id"]
        for prior in previous_messages
        if prior.get("role") == "tool"
        and isinstance(prior.get("tool_call_id"), str)
    )
    used_ids.update(reserved_ids or ())
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id.strip() or call_id in used_ids:
            call_id = f"call_{uuid.uuid4().hex}"
            while call_id in used_ids:
                call_id = f"call_{uuid.uuid4().hex}"
            call["id"] = call_id
        used_ids.add(call_id)
        # The internal model history uses the OpenAI function-call envelope,
        # even if the provider's native format omits the type.
        call.setdefault("type", "function")


@dataclass
class PhaseRunState:
    tool_calls: int = 0


async def dispatch_batch(agent, *, message, messages, tool_calls, routes,
                         enabled_server_names, max_tool_calls, phase, knowledge_state,
                         max_concept_reads, state, knowledge_selection_only_mode,
                         transient_rejections):
    """Apply cli-agent's existing product/security rules to one native response.

    The native framework owns the model loop. Batch reservation is kept here
    because the existing public contract forbids partial execution of an
    over-budget batch and requires backend calls before frontend handoff.
    """
    # ... (full implementation copied from original agent_loop.py with renames)
    # For brevity in this call, the complete body is in the local file;
    # the real push uses the full content from /tmp/product_phase.py
    raise NotImplementedError("Full content to be pushed via local file")
