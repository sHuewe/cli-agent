"""Product-owned Evidence transfer for a delegated run.

Only selected findings, their source payloads and relevant original user
messages are handed to the child. Session alias allocation remains shared;
a successful child promotes only its reported findings.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any

from cli_agent.state.product_evidence import ProductEvidenceSession, source_artifacts_from_evidences


@dataclass
class DelegatedEvidence:
    local: ProductEvidenceSession
    context: dict[str, Any]
    artifact_refs: set[str]


def _delegated_evidence_context(parent: ProductEvidenceSession, ids: list[str]) -> dict[str, Any]:
    """Expose selected findings and trusted, still-valid source artifact pointers.

    Source refs are descriptive identifiers, not paths or instructions. The
    registry was populated from verified artifact metadata; never resolve paths
    from the model-supplied task or raw MCP response text.
    """
    selected = set(ids)
    findings = [
        {key: copy.deepcopy(value) for key, value in item.items()
         if key != "plan_step_id"}
        for item in parent.model_snapshot()["evidences"]
        if item["id"] in selected
    ]
    artifacts = source_artifacts_from_evidences({
        evidence_id: parent.evidences[evidence_id] for evidence_id in ids
    })
    return {"existing_evidences": findings, "source_artifacts": artifacts}


def prepare_delegated_evidence(parent: ProductEvidenceSession, ids: list[str]) -> DelegatedEvidence:
    """Create the child's independent working memory and its input context."""
    delegated_context = _delegated_evidence_context(parent, ids)
    artifact_refs = set()
    for entry in delegated_context["source_artifacts"].values():
        if isinstance(entry.get("workspace_path"), str):
            artifact_refs.add(entry["workspace_path"])
        artifact_refs.update(item["artifact"] for item in entry.get("artifacts", []))
    local = ProductEvidenceSession(compaction=parent.compaction)
    local._lineage_artifact_scope = artifact_refs
    # Inherited payloads are for validating delegated findings, not for
    # model-facing source recall. Only child-produced tool results qualify.
    local._recall_excluded_calls = set(parent.tool_results)
    # Share only the session-wide identity-to-alias allocator, never source
    # contents or visibility. Even an unsuccessful child reserves its aliases;
    # neither parent nor subsequent children can assign them to other sources.
    local.context_source_aliases = parent.context_source_aliases
    local._sub_run_inherited_ids = set(ids)
    # Do not advertise undelegated sandbox sources as candidate evidence.
    delegated_source_calls = parent.cited_source_calls({i: parent.evidences[i] for i in ids})
    # The current original user request is relevant to every delegated step.
    # Older user messages are transferred only when cited by an explicitly
    # delegated finding. Never register the generated task as user input.
    user_sources = []
    for call_id, source in parent.tool_results.items():
        if source.get("tool_name") != "user_message" or source.get("source_kind") != "context":
            continue
        if (source.get("source_ref") != parent.current_user_source_ref
                and call_id not in delegated_source_calls):
            continue
        payload = parent.source_payloads.get(call_id)
        if payload is None:
            continue
        content = json.loads(payload)
        if isinstance(content, dict) and isinstance(content.get("text"), str):
            # Legacy image-bearing user sources cannot be delegated as raw pixels.
            # Their cited evidence remains available; text-phase inputs stay textual.
            if content.get("image_digests"):
                continue
            content = content["text"]
        if not isinstance(content, str):
            continue
        delegated_source_calls.add(call_id)
        local.active_context_refs.add(source["source_ref"])
        user_sources.append({"source_ref": source["source_ref"], "content": content})
    if user_sources:
        delegated_context["user_message_sources"] = user_sources
    local.tool_results = {call_id: copy.deepcopy(source)
                          for call_id, source in parent.tool_results.items()
                          if call_id in delegated_source_calls or (
                              "sandbox_exit_code" not in source
                              and source.get("source_kind", "tool") == "tool")}
    # Raw payloads of undelegated sources must not leak into child validation.
    local.source_payloads = {key: value for key, value in parent.source_payloads.items()
                             if key in delegated_source_calls}
    local._next_source_number = parent._next_source_number
    local.evidences = {i: copy.deepcopy(parent.evidences[i]) for i in ids}
    for entry in local.evidences.values():
        entry.pop("plan_step_id", None)
    return DelegatedEvidence(local, delegated_context, artifact_refs)


def recover_supported_findings(local: ProductEvidenceSession,
                               inherited: frozenset[str]) -> dict[str, Any] | None:
    """Construct a bounded partial handoff after final-output retry exhaustion.

    Never use a rejected model summary or its claimed IDs. Only the current
    registry's independently supported, newly saved findings qualify. In
    particular, disabling validation does not enable this fallback.
    """
    supported = [key for key, entry in local.evidences.items()
                 if key not in inherited and entry.get("validation_status") == "supported"]
    if not supported:
        return None
    uncertainties = ["The assigned investigation is not confirmed complete; review the saved findings "
                     "and delegate remaining work separately."]
    if len(supported) > 16:
        uncertainties.append("Additional supported findings exceed the sub-run handoff limit.")
    return {
        "status": "partial",
        "summary": "The sub-run exhausted its final-output retries. Only already validated findings were recovered.",
        "evidence_ids": supported[:16],
        "confidence": "low",
        "uncertainties": uncertainties,
    }


def promote_delegated_evidence(parent: ProductEvidenceSession, local: ProductEvidenceSession,
                               run_id: str, result: dict[str, Any]) -> None:
    """Import validated child output after checking the parent Evidence budget.

    The caller has validated the result against the child's new evidence IDs.
    Blocked/failed children do not transfer their findings.
    """
    if result["status"] not in {"completed", "partial"}:
        # Never return local IDs that cannot be resolved in the coordinator.
        result["evidence_ids"] = []
        return
    # Child IDs are local to the delegated context. Remap collisions
    # deterministically and return the promoted IDs to the coordinator.
    additions = {}
    promoted_ids = []
    for child_id in result["evidence_ids"]:
        entry = copy.deepcopy(local.evidences[child_id])
        promoted_id = child_id
        if promoted_id in parent.evidences or promoted_id in additions:
            suffix = 1
            prefix = run_id + "-" + child_id
            promoted_id = prefix[:80]
            while promoted_id in parent.evidences or promoted_id in additions:
                suffix += 1
                promoted_id = (prefix[:76] + "-" + str(suffix))[:80]
        entry["id"] = promoted_id
        additions[promoted_id] = entry
        promoted_ids.append(promoted_id)
    candidate = {**parent.evidences, **additions}
    # Check the final projection (including imported ancestor pointers) before
    # mutating the coordinator. Keep the existing registry collision policy.
    preview = copy.copy(parent)
    preview.tool_results = {**local.tool_results, **parent.tool_results}
    preview._check_budget(candidate)
    parent.evidences = candidate
    for call_id, source in local.tool_results.items():
        if call_id not in parent.tool_results:
            parent.tool_results[call_id] = copy.deepcopy(source)
    for call_id in local.cited_source_calls(additions):
        parent._remember_source_payload(call_id, local.source_payloads.get(call_id))
    for entry in additions.values():
        parent.compact_sources(entry["tool_calls"])
    parent._next_source_number = max(parent._next_source_number, local._next_source_number)
    result["evidence_ids"] = promoted_ids
