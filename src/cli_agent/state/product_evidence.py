"""Product-owned source metadata and plan state over the native evidence session.

The native capability owns evidence mutations and inference. This adapter
preserves the product's source IDs, artifact provenance and saved-session wire
format while keeping its optional task plan independent of evidence records.
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any

from cli_agent.evidence.capability import EvidenceCapability, EvidenceSession
from cli_agent.evidence.compaction import EvidenceCompactionConfig
from cli_agent.evidence.core import EvidenceInputError, visible_evidence_state
from cli_agent.state.product_sources import ProductSourceRegistry
from cli_agent.state.plan import COMPLETE_PLAN_STEP_TOOL, CREATE_PLAN_TOOL, PLAN_TOOL, MAX_PLAN_EVIDENCE_REFS, PlanState, PlanValidationError


def source_artifacts_from_evidences(entries: dict) -> dict[str, dict[str, Any]]:
    """Expose only live, backend-verified artifacts cited by saved evidences.

    Each source_ref appears at most once, regardless of how many findings cite
    it. No model-supplied paths or unrelated tool results enter this mapping.
    """
    return _source_artifacts(source for evidence in entries.values() for source in evidence["tool_calls"])


def _source_artifacts(sources) -> dict[str, dict[str, Any]]:
    artifacts: dict[str, dict[str, Any]] = {}
    for source in sources:
        ref = source.get("source_ref")
        path = source.get("workspace_path")
        if not isinstance(ref, str) or source.get("artifact_expired"):
            continue
        entry: dict[str, Any] = {}
        sandbox_artifacts = source.get("sandbox_artifacts")
        if isinstance(sandbox_artifacts, list) and sandbox_artifacts:
            entry["artifacts"] = copy.deepcopy(sandbox_artifacts)
        if not isinstance(path, str) or not path:
            if entry:
                artifacts[ref] = entry
            continue
        entry["workspace_path"] = path
        records_path = source.get("records_path")
        if isinstance(records_path, str):
            entry["records_path"] = records_path
        record_sets = source.get("record_sets")
        if isinstance(record_sets, list):
            pointers = [
                {"records_path": item["records_path"]}
                for item in record_sets
                if isinstance(item, dict)
                and isinstance(item.get("records_path"), str)
            ]
            if pointers:
                entry["record_sets"] = pointers
        artifacts[ref] = entry
    return artifacts



class ProductEvidenceSession(ProductSourceRegistry, EvidenceSession):
    def __init__(self, *, compaction: EvidenceCompactionConfig = EvidenceCompactionConfig()):
        self._plan_state = PlanState()
        # The coordinator already owns the session artifacts. A delegated
        # run instead uses the same mutable scope as its trusted dispatcher.
        self._lineage_artifact_scope: set[str] | None = None
        super().__init__(compaction=compaction)

    @property
    def plan(self):
        return self._plan_state.plan

    @plan.setter
    def plan(self, value):
        self._plan_state.plan = value

    def update_plan(self, args, *, validation_required=False, allow_completion=True, operation=None):
        """Check completed steps and commit plan/protection together."""
        candidate = self._plan_state.propose(args, operation=operation)
        previous = {step["id"]: step for step in (self.plan or {}).get("steps", [])}
        # Only the trusted host may use the legacy combined mutation API.
        # Model-facing create/update cannot set completed or evidence_refs.
        # Changes to an existing completed step still recheck its linked
        # evidence, but an explicitly unbacked completion remains editable.
        completing = [step for step in candidate["steps"]
                      if step["status"] == "completed" and step != previous.get(step["id"])]
        return self._commit_plan(candidate, completing, validation_required=validation_required,
                                 allow_completion=allow_completion, require_evidence=operation is None,
                                 model_facing=operation is not None)

    def complete_plan_step(self, args, *, validation_required=False, allow_completion=True):
        """Resolve IDs at commit time, never persist floating evidence links."""
        if not isinstance(args, dict) or set(args) - {"step_id", "evidence_ids", "source_refs"}:
            raise PlanValidationError(
                "complete_plan_step accepts only step_id, evidence_ids (saved finding IDs) "
                "and source_refs (successful S tool results); both lists are optional."
            )
        if "step_id" not in args:
            raise PlanValidationError("complete_plan_step requires step_id.", missing_fields=["step_id"])
        ids, sources = args.get("evidence_ids", []), args.get("source_refs", [])
        for field, values, pattern in (
            ("evidence_ids", ids, r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}"),
            ("source_refs", sources, r"S[1-9][0-9]{0,4}"),
        ):
            if (not isinstance(values, list) or len(values) > MAX_PLAN_EVIDENCE_REFS
                    or any(not isinstance(value, str) or not re.fullmatch(pattern, value) for value in values)
                    or len(values) != len(set(values))):
                raise PlanValidationError(f"{field} must be a list of distinct valid "
                                          f"{'evidence IDs' if field == 'evidence_ids' else 'S references'} (at most 16).")
        if len(ids) + len(sources) > MAX_PLAN_EVIDENCE_REFS:
            raise PlanValidationError("Use at most 16 evidence_ids and source_refs combined.")
        if not allow_completion:
            raise ValueError("Complete plan steps in a separate model response after evidence changes.")
        # Validate step existence and shape before resolving finding versions.
        candidate = self._plan_state.propose_completion({"step_id": args["step_id"], "evidence_refs": sources})
        if ids:
            if any(key not in self.evidences for key in ids):
                raise EvidenceInputError("Unknown evidence ID. Use evidence_id from a successful add/update_evidence result.")
            self.sync_evidence_sources()
            if any(key not in self.evidence_source_refs for key in ids):
                raise EvidenceInputError("Current evidence version unavailable; no plan changes applied.")
            candidate = self._plan_state.propose_completion({
                "step_id": args["step_id"],
                "evidence_refs": [*sources, *(self.evidence_source_refs[key] for key in ids)],
            })
        step = next(step for step in candidate["steps"] if step["id"] == args["step_id"])
        result = self._commit_plan(candidate, [step], validation_required=validation_required,
                                   allow_completion=allow_completion, require_evidence=False, model_facing=True)
        if not step["evidence_refs"]:
            message = (
                "Step completed without evidence. Creating and linking evidence for the "
                "result is recommended; call agent__complete_plan_step again with its "
                "evidence_ids when available."
            )
            result["message"] = (result.get("message", "") + " " + message).strip()
        elif all(ref.startswith("S") for ref in step["evidence_refs"]):
            message = (
                "Step completed with tool-result references, not validated evidence. "
                "For significant findings, calculations or interpretations, creating and "
                "linking evidence is recommended."
            )
            result["message"] = (result.get("message", "") + " " + message).strip()
        return result

    def _commit_plan(self, candidate, completing, *, validation_required, allow_completion, require_evidence,
                     model_facing=False):
        # A trusted human override may change an old source; do not reopen or
        # revalidate otherwise untouched completed steps.
        if completing and not allow_completion:
            raise ValueError("Complete plan steps in a separate model response after evidence changes.")
        missing_refs = [step["id"] for step in completing if not step.get("evidence_refs", [])]
        if require_evidence and missing_refs:
            raise PlanValidationError(
                f"Completed plan step {missing_refs[0]} requires evidence_refs containing "
                "at least one current E-version or registered tool-result S reference. "
                "First save supporting evidence and wait for acceptance; then in a separate "
                "model response use its current E-version references in evidence_refs. "
                "Otherwise keep the step in progress. No changes were applied.",
                step_errors=[{"step_id": step_id, "missing_fields": ["evidence_refs"]}
                             for step_id in missing_refs],
            )
        refs = set()
        for step in completing:
            refs.update(step.get("evidence_refs", []))
        source_refs = {ref for ref in refs if ref.startswith("S")}
        evidence_refs = refs - source_refs
        if source_refs:
            registered = {source.get("source_ref") for source in self.tool_results.values()
                          if source.get("source_kind", "tool") == "tool"
                          and source.get("sandbox_exit_code", 0) == 0}
            if not source_refs <= registered:
                raise ValueError("Unknown or unsuccessful tool-result source reference.")
        if evidence_refs:
            resolved = self.resolve_current_evidence_refs(sorted(evidence_refs))
            accepted = {"supported", "user_provided"}
            if not validation_required:
                accepted.add("not_validated")
            for step in completing:
                if any(self.evidences[resolved[ref]].get("validation_status", "not_validated") not in accepted
                       for ref in step["evidence_refs"] if ref in evidence_refs):
                    raise ValueError(f"Plan step {step['id']} requires accepted evidence.")
        result = self._plan_state.plan_response(self.plan, candidate,
                                               project=self._model_plan if model_facing else None)
        if evidence_refs:
            self.protect_evidences(sorted(evidence_refs))
        self.plan = candidate
        return result

    def _model_plan(self, plan):
        """Show stable IDs to the model while retaining version refs in saved state."""
        if plan is None:
            return None
        by_ref = {source["source_ref"]: source["label"] for source in self.tool_results.values()
                  if source.get("source_kind") == "evidence"}
        # Task-protected identity mappings survive human edits and source eviction.
        by_ref.update(self._protected_evidences)
        projected = copy.deepcopy(plan)
        for step in projected["steps"]:
            if "evidence_refs" in step:
                refs = step.pop("evidence_refs")
                step["evidence_ids"] = [by_ref[ref] for ref in refs if ref.startswith("E") and ref in by_ref]
                step["source_refs"] = [ref for ref in refs if ref.startswith("S")]
        return projected

    def compact_plan(self, plan):
        return PlanState.compact_plan(self._model_plan(plan))

    def begin_task(self):
        from cli_agent.native.tool_results import clear_pending_tool_results
        clear_pending_tool_results(self)
        self.plan = None
        self.unprotect_evidences()
        super().begin_task()
        for source in self.tool_results.values():
            self.expire_artifact_source(source)
        for record in self.evidences.values():
            record.pop("plan_step_id", None)  # migrate an old persisted entry
            for source in record["tool_calls"]:
                self.expire_artifact_source(source)

    def set_user_evidence_at_checkpoint(self, args, *, create):
        """Exclusive product worker is suspended at a main request boundary.

        The trusted session controller, not an LLM tool, authorizes this path.
        Do not clear the native capability's active/concurrency guard.
        """
        self._set_user_evidence(args, create=create)

    def release_changed_evidence_sources(self, before):
        # A manual edit/delete may invalidate a previous compaction decision.
        # Re-expose original tool results unless another unchanged record cites
        # them. Keep unrelated rejection compaction and immutable source IDs.
        unchanged = self.cited_source_calls({key: entry for key, entry in self.evidences.items()
                                             if entry == before.get(key)})
        changed = {source["call_id"] for source in self.lineage_sources([
            source for key, entry in before.items() if entry != self.evidences.get(key)
            for source in entry["tool_calls"]]) if source.get("source_kind", "tool") == "tool"}
        self.compacted.difference_update(changed - unchanged)

    def _source_catalog_entry(self, call_id):
        entry = super()._source_catalog_entry(call_id)
        source = self.tool_results[call_id]
        # Only locally authorized, nonexpired artifact pointers. Inherited
        # sources are explicitly excluded from the child's recall catalog.
        if call_id not in self._recall_excluded_calls:
            entry.update(_source_artifacts([source]).get(source["source_ref"], {}))
        return entry

    def _model_source_artifacts(self, entries):
        """Keep compacted ancestor pointers visible without expanding delegation."""
        direct = [source for entry in entries.values() for source in entry["tool_calls"]]
        direct_ids = {source["call_id"] for source in direct}
        ancestors = _source_artifacts(source for source in self.lineage_sources(direct)
                                      if source["call_id"] not in direct_ids)
        scope = self._lineage_artifact_scope
        if scope is not None:
            # Ancestor snapshots can be present in a child for validation
            # without giving that child permission to reopen the artifacts.
            for entry in ancestors.values():
                if entry.get("workspace_path") not in scope:
                    for key in ("workspace_path", "records_path", "record_sets"):
                        entry.pop(key, None)
                if "artifacts" in entry:
                    allowed = [item for item in entry["artifacts"] if item.get("artifact") in scope]
                    if allowed:
                        entry["artifacts"] = allowed
                    else:
                        entry.pop("artifacts")
        return {**{ref: entry for ref, entry in ancestors.items() if entry},
                **_source_artifacts(direct)}

    def model_snapshot(self):
        snapshot = super().model_snapshot()
        if self.plan is not None:
            snapshot["plan"] = self._model_plan(self.plan)
        artifacts = self._model_source_artifacts(self.evidences)
        if artifacts:
            snapshot["source_artifacts"] = artifacts
        return snapshot

    def _check_budget(self, entries):
        super()._check_budget(entries)
        # Authorized artifact metadata is projected too; retain the product's
        # evidence size bound independently of its bounded task plan.
        projected = visible_evidence_state(entries)
        for item in projected["evidences"]:
            item["validation_status"] = entries[item["id"]].get("validation_status", "not_validated")
        artifacts = self._model_source_artifacts(entries)
        if artifacts:
            projected["source_artifacts"] = artifacts
        if len(json.dumps(projected, ensure_ascii=False).encode("utf-8")) > 32000:
            raise EvidenceInputError("Evidence state exceeds the size limit.")

    def snapshot(self):
        return {"evidences": copy.deepcopy(list(self.evidences.values())),
                **({"plan": copy.deepcopy(self.plan)} if self.plan is not None else {}),
                "compacted_tool_call_ids": sorted(self.compacted)}

    def tool_definitions(self):
        return [copy.deepcopy(CREATE_PLAN_TOOL), copy.deepcopy(PLAN_TOOL), copy.deepcopy(COMPLETE_PLAN_STEP_TOOL), *[
            {"type": "function", "function": {"name": tool.name,
             "description": tool.description, "parameters": copy.deepcopy(tool.parameters_json_schema)}}
            for tool in EvidenceCapability.tool_definitions()
        ]]

    def project(self, messages):
        from cli_agent.native.provider import native_messages, product_messages
        capability = EvidenceCapability(session=self, registered_sources=True, product_state_message=True)
        return product_messages(capability.project_registered_preview(
            native_messages(messages, trusted_tool_results=True)))
