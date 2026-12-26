"""Model-facing, narrowly scoped evidence and plan operations.

The persisted state and verified provenance registry belong to EvidenceState.
No model-supplied tool name, artifact path or call-id is accepted here.
"""
from __future__ import annotations

import copy
import json
from typing import Any

from cli_agent.evidence.core import (
    EvidenceStore, EvidenceInputError, EvidenceValidationRejected as EvidenceValidationRejected,
    visible_evidence_state as core_visible_evidence_state,
)

PLAN_TOOL_NAME = "agent__update_plan"
ADD_EVIDENCE_TOOL_NAME = "agent__add_evidence"
UPDATE_EVIDENCE_TOOL_NAME = "agent__update_evidence"
REMOVE_EVIDENCE_TOOL_NAME = "agent__remove_evidence"

_STATUSES = ("pending", "in_progress", "completed", "blocked", "skipped")




def source_artifacts_from_evidences(entries: dict) -> dict[str, dict[str, Any]]:
    """Expose only live, backend-verified artifacts cited by saved evidences.

    Each source_ref appears at most once, regardless of how many findings cite
    it. No model-supplied paths or unrelated tool results enter this mapping.
    """
    artifacts: dict[str, dict[str, Any]] = {}
    for evidence in entries.values():
        for source in evidence["tool_calls"]:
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


def visible_evidence_state(entries: dict, plan: dict | None) -> dict:
    """Product projection adds product-owned plan links and authorized artifacts."""
    state = core_visible_evidence_state(entries)
    for item in state["evidences"]:
        record = entries[item["id"]]
        if "plan_step_id" in record:
            item["plan_step_id"] = record["plan_step_id"]
    if plan is not None:
        state["plan"] = copy.deepcopy(plan)
    artifacts = source_artifacts_from_evidences(entries)
    if artifacts:
        state["source_artifacts"] = artifacts
    return state


def annotate_source_result(content: str, *, source_ref: str, tool_name: str) -> str:
    """Label a verified result without breaking JSON object consumers.

    The caller must register the successful result in the trusted registry first.
    The source reference is always server generated, never read from tool text.
    """
    try:
        decoded = json.loads(content)
    except (TypeError, ValueError):
        decoded = None
    if isinstance(decoded, dict):
        decoded["source_ref"] = source_ref
        return json.dumps(decoded, ensure_ascii=False)
    return f"[Quelle {source_ref}: {tool_name}]\n" + content


def _tool(name: str, description: str, fields: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {
            "type": "object", "additionalProperties": False,
            "required": required, "properties": fields,
        },
    }}


_STEP_FIELDS = {
    "id": {"type": "string", "maxLength": 80},
    "description": {"type": "string", "maxLength": 320},
    "status": {"type": "string", "enum": list(_STATUSES)},
}
_REF_FIELDS = {
    "type": "array", "minItems": 1, "maxItems": 16,
    "items": {"type": "string", "pattern": r"^[SCE][1-9][0-9]*$"},
}
_EVIDENCE_FIELDS = {
    "id": {"type": "string", "maxLength": 80},
    "type": {"type": "string", "enum": ["observation", "calculation", "hypothesis"]},
    "statement": {"type": "string", "maxLength": 1200},
    "plan_step_id": {"type": "string", "maxLength": 80},
    "source_refs": _REF_FIELDS,
}

MODEL_TOOLS = (
    _tool(
        PLAN_TOOL_NAME,
        "Create or patch only the current task's plan. Initially provide goal and "
        "complete steps (id, description, status). On later calls patch steps by id "
        "(e.g. only id and status); new steps need description and status. "
        "Plan is reset for each new user task; evidences stay in this session.",
        {
            "goal": {"type": "string", "maxLength": 300},
            "steps": {"type": "array", "minItems": 1, "maxItems": 16,
                      "items": {"type": "object", "additionalProperties": False,
                                "required": ["id"], "properties": _STEP_FIELDS}},
            "remove_step_ids": {"type": "array", "items": {"type": "string"}},
        },
        [],
    ),
    _tool(
        ADD_EVIDENCE_TOOL_NAME,
        "Save one new evidence using source_refs from completed tools (S...), "
        "provided context (C...), or existing findings (E...). Never repeat "
        "facts already present in context merely to save them; derive new findings. "
        "Use exact server-issued refs, NOT tool call IDs or evidence IDs. "
        "When correcting a rejected finding, reuse exactly its original evidence ID; "
        "use a new ID only for a different finding. "
        "When a plan exists, provide its plan_step_id.",
        _EVIDENCE_FIELDS, ["id", "type", "statement", "source_refs"],
    ),
    _tool(
        UPDATE_EVIDENCE_TOOL_NAME,
        "Revise one existing session evidence by id; provide only changed "
        "fields. Omitted fields including sources remain unchanged. "
        "Set remove=true (and only id) to delete an obsolete evidence. "
        "For source changes use exact S/C/E source refs, NOT tool call IDs. "
        "When correcting a rejected revision, retry using exactly the same evidence ID.",
        {**_EVIDENCE_FIELDS, "remove": {"type": "boolean"}},
        ["id"],
    ),
    _tool(
        REMOVE_EVIDENCE_TOOL_NAME,
        "Remove one or more strictly redundant, obsolete or disproven session "
        "evidences by id. Other evidences and their sources are preserved.",
        {"evidence_ids": {"type": "array", "minItems": 1, "maxItems": 64,
                          "uniqueItems": True, "items": {"type": "string"}}},
        ["evidence_ids"],
    ),
)


class EvidenceOperationsMixin(EvidenceStore):
    def tool_definitions(self) -> list[dict[str, Any]]:
        if not hasattr(self, "_model_evidence_tools"):
            self._model_evidence_tools = copy.deepcopy(MODEL_TOOLS)
            self.refresh_model_tools()
        return self._model_evidence_tools

    def refresh_model_tools(self) -> None:
        tools = getattr(self, "_model_evidence_tools", None)
        if tools is None:
            return
        # Keep every source cited by a persisted finding selectable even
        # after more than 96 new completions. The registry itself stays
        # authoritative for validation (and can evict only uncited sources).
        cited_ids = {
            source["call_id"]
            for evidence in self.evidences.values()
            for source in evidence["tool_calls"]
        }
        refs = [item["source_ref"] for item in self.tool_results.values()
                if "source_ref" in item and item.get("source_kind", "tool") == "tool"]
        cited_refs = [item["source_ref"] for call_id, item in self.tool_results.items()
                      if call_id in cited_ids and "source_ref" in item
                      and item.get("source_kind", "tool") == "tool"]
        offered = list(dict.fromkeys([*cited_refs, *refs[-96:],
                                     *sorted(self.active_context_refs)]))
        for tool, template in zip(tools, MODEL_TOOLS):
            tool.clear()
            tool.update(copy.deepcopy(template))
            if getattr(self, "_sub_run_no_plan", False) and tool["function"]["name"] != PLAN_TOOL_NAME:
                tool["function"]["parameters"]["properties"].pop("plan_step_id", None)
                tool["function"]["description"] += (
                    " Sub-run has no local plan: omit plan_step_id; coordinator "
                    "assigns its plan step when findings are imported."
                )
            if tool["function"]["name"] in {ADD_EVIDENCE_TOOL_NAME, UPDATE_EVIDENCE_TOOL_NAME} and offered:
                source_items = tool["function"]["parameters"]["properties"]["source_refs"]["items"]
                source_items["enum"] = offered

    def begin_task(self) -> None:
        self.plan = None
        super().begin_task()
        for source in self.tool_results.values():
            self._expire_source(source)
        for evidence in self.evidences.values():
            evidence.pop("plan_step_id", None)
            for source in evidence["tool_calls"]:
                self._expire_source(source)
        self.refresh_model_tools()
    @staticmethod
    def _expire_source(source: dict) -> None:
        if "workspace_path" in source or "sandbox_artifacts" in source:
            for key in ("workspace_path", "records_path", "record_sets", "sandbox_artifacts"):
                source.pop(key, None)
            source["artifact_expired"] = True

    def _validated_record(self, args: dict) -> dict:
        if not isinstance(args, dict):
            raise EvidenceInputError("Evidence arguments must be an object.")
        step = args.get("plan_step_id")
        if self.plan is not None:
            if not isinstance(step, str) or step not in {s["id"] for s in self.plan["steps"]}:
                raise EvidenceInputError("plan_step_id muss einen aktuellen Planschritt bezeichnen.")
        elif "plan_step_id" in args and not getattr(self, "_sub_run_no_plan", False):
            raise EvidenceInputError("plan_step_id is not allowed without a plan.")
        record = super()._validated_record({k: v for k, v in args.items() if k != "plan_step_id"})
        if self.plan is not None:
            record["plan_step_id"] = step
        return record
    def _check_budget(self, entries: dict, plan: dict | None = None) -> None:
        if len(entries) > 64:
            raise EvidenceInputError("Evidence limit exceeded.")
        state = visible_evidence_state(entries, self.plan if plan is None else plan)
        if len(json.dumps(state, ensure_ascii=False).encode("utf-8")) > 32000:
            raise EvidenceInputError("Evidence state exceeds the size limit.")

    def _update_fields(self) -> set[str]:
        return super()._update_fields() | {"plan_step_id"}

    def _patch_record(self, record: dict, args: dict) -> None:
        if "plan_step_id" in args and not getattr(self, "_sub_run_no_plan", False):
            sid = args["plan_step_id"]
            if self.plan is None or sid not in {s["id"] for s in self.plan["steps"]}:
                raise EvidenceInputError("Invalid plan_step_id.")
            record["plan_step_id"] = sid

    def merge_key(self, record: dict) -> tuple:
        return (record["type"], record.get("plan_step_id"))
    @staticmethod
    def compact_plan(plan: dict | None) -> dict | None:
        if plan is None:
            return None
        return {
            "goal": plan["goal"],
            "steps": [
                {"id": step["id"], "status": step["status"]}
                for step in plan["steps"]
            ],
        }

    @classmethod
    def plan_response(cls, before: dict | None, after: dict) -> dict:
        """Describe the committed plan change for the model."""
        kind = "created" if before is None else (
            "unchanged" if before == after else "updated"
        )
        changes = []
        old_steps = {step["id"]: step for step in before["steps"]} if before else {}
        new_steps = {step["id"]: step for step in after["steps"]}
        for step_id, step in new_steps.items():
            previous = old_steps.get(step_id)
            if previous is None:
                changes.append({"id": step_id, "action": "added", "status": step["status"]})
            else:
                fields = {
                    key: {"before": previous[key], "after": step[key]}
                    for key in ("description", "status")
                    if previous[key] != step[key]
                }
                if fields:
                    changes.append({"id": step_id, "action": "changed", "fields": fields})
        for step_id in old_steps:
            if step_id not in new_steps:
                changes.append({"id": step_id, "action": "removed"})
        if before is not None and before["goal"] != after["goal"]:
            changes.insert(0, {
                "action": "goal_changed",
                "before": before["goal"], "after": after["goal"],
            })
        result = {"status": kind, "plan": cls.compact_plan(after)}
        if changes:
            result["changes"] = changes
        if kind == "unchanged":
            result["message"] = "Plan unchanged. Do not repeat the same call."
        return result

    def update_plan(self, args: dict) -> dict:
        if not isinstance(args, dict) or not args or set(args) - {"goal", "steps", "remove_step_ids"}:
            raise EvidenceInputError("update_plan erwartet goal, steps oder remove_step_ids.")
        if self.plan is None:
            if set(args) != {"goal", "steps"}:
                raise EvidenceInputError("Initial plan requires goal and complete steps.")
            candidate = self._validate_plan(args)
        else:
            candidate = copy.deepcopy(self.plan)
            if "goal" in args:
                candidate["goal"] = args["goal"]
            seen = set()
            for patch in args.get("steps", []):
                if (not isinstance(patch, dict) or "id" not in patch
                        or set(patch) - {"id", "description", "status"}):
                    raise EvidenceInputError("Planschritt braucht id sowie optionale description/status.")
                sid = patch["id"]
                if sid in seen:
                    raise EvidenceInputError("Doppelte Planschritt-ID.")
                seen.add(sid)
                old = next((v for v in candidate["steps"] if v["id"] == sid), None)
                if old is None:
                    if set(patch) != {"id", "description", "status"}:
                        raise EvidenceInputError("Neuer Planschritt braucht description und status.")
                    candidate["steps"].append(copy.deepcopy(patch))
                else:
                    old.update({k: v for k, v in patch.items() if k != "id"})
            remove = args.get("remove_step_ids", [])
            if not isinstance(remove, list) or len(remove) != len(set(remove)) or any(
                not isinstance(x, str) for x in remove
            ):
                raise EvidenceInputError("Invalid remove_step_ids.")
            if any(v.get("plan_step_id") in remove for v in self.evidences.values()):
                raise EvidenceInputError("Planschritt wird noch von einer Evidence verwendet.")
            candidate["steps"] = [s for s in candidate["steps"] if s["id"] not in remove]
            candidate = self._validate_plan(candidate)
            valid = {s["id"] for s in candidate["steps"]}
            if any(v.get("plan_step_id") not in (None, *valid)
                   for v in self.evidences.values()):
                raise EvidenceInputError("Evidence verliert ihre Planschritt-Zuordnung.")
        self._check_budget(self.evidences, plan=candidate)
        before = copy.deepcopy(self.plan)
        self.plan = candidate
        return self.plan_response(before, candidate)
