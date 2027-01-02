"""Product-only, task-local planning state; no Evidence dependency."""
from __future__ import annotations

import copy
import re
from typing import Any, Literal

MAX_PLAN_STEPS = 16
MAX_PLAN_GOAL_LENGTH = 300
MAX_PLAN_DESCRIPTION_LENGTH = 320
MAX_PLAN_EVIDENCE_REFS = 16
_PLAN_STATUSES = frozenset({"pending", "in_progress", "completed", "blocked", "skipped"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}\Z")
_STEP_FIELDS = ("id", "description", "status")


class PlanValidationError(ValueError):
    """A rejected plan proposal with bounded, model-facing repair information."""

    def __init__(self, message: str, **details: Any):
        super().__init__(message)
        self.details = details


def _missing_step_fields(steps: Any, existing_ids: set[str]) -> dict[str, Any]:
    """Report all missing fields up to the plan's step limit, without echoing raw input."""
    if not isinstance(steps, list):
        return {}
    errors = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue  # The existing shape validator handles malformed entries.
        step_id = step.get("id")
        valid_id = isinstance(step_id, str) and _ID.fullmatch(step_id) is not None
        required = ("id",) if valid_id and step_id in existing_ids else _STEP_FIELDS
        missing = [field for field in required if field not in step]
        if not missing:
            continue
        if len(errors) == MAX_PLAN_STEPS:
            return {"step_errors": errors, "more_step_errors": True}
        errors.append({
            "step_index": index,
            **({"step_id": step_id} if valid_id else {}),
            "missing_fields": missing,
        })
    return {"step_errors": errors} if errors else {}


def validate_plan(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {"goal", "steps"}:
        raise ValueError("Plan requires exactly goal and steps.")
    goal, steps = value["goal"], value["steps"]
    if not isinstance(goal, str) or not goal.strip() or len(goal) > MAX_PLAN_GOAL_LENGTH:
        raise ValueError("Plan-Ziel fehlt oder ist zu lang.")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_PLAN_STEPS:
        raise ValueError("Plan requires between 1 and 16 steps.")
    seen: set[str] = set()
    for step in steps:
        required = set(_STEP_FIELDS)
        if not isinstance(step, dict) or not required <= set(step) <= required | {"evidence_refs"}:
            raise ValueError("Plan step requires id, description and status; evidence_refs is optional.")
        step_id, description, status = (
            step["id"], step["description"], step["status"],
        )
        if not isinstance(step_id, str) or not _ID.fullmatch(step_id):
            raise ValueError("Invalid plan step ID.")
        if step_id in seen:
            raise ValueError("Duplicate plan step ID.")
        seen.add(step_id)
        if (not isinstance(description, str) or not description.strip()
                or len(description) > MAX_PLAN_DESCRIPTION_LENGTH):
            raise ValueError("Beschreibung des Planschritts fehlt oder ist zu lang.")
        if not isinstance(status, str) or status not in _PLAN_STATUSES:
            raise ValueError("Invalid plan step status.")
        refs = step.get("evidence_refs", [])
        if (not isinstance(refs, list) or len(refs) > MAX_PLAN_EVIDENCE_REFS
                or any(not isinstance(ref, str) or not re.fullmatch(r"[ES][1-9][0-9]{0,4}", ref)
                       for ref in refs) or len(refs) != len(set(refs))):
            raise ValueError("Plan evidence_refs must be distinct E or S references (at most 16).")
    return copy.deepcopy(value)


class PlanState:
    def __init__(self):
        self.plan = None

    _validate_plan = staticmethod(validate_plan)

    @staticmethod
    def compact_plan(plan: dict | None) -> dict | None:
        if plan is None:
            return None
        return {
            "goal": plan["goal"],
            "steps": [
                {"id": step["id"], "status": step["status"],
                 **{key: list(step[key]) for key in ("evidence_refs", "evidence_ids", "source_refs") if key in step}}
                for step in plan["steps"]
            ],
        }

    @classmethod
    def plan_response(cls, before: dict | None, after: dict, *, project=None) -> dict:
        """Describe the committed plan change for the model."""
        kind = "created" if before is None else (
            "unchanged" if before == after else "updated"
        )
        # Compare the committed versions for status, but describe links using
        # the caller's model-facing projection when provided.
        raw_old = {step["id"]: step for step in before["steps"]} if before else {}
        raw_new = {step["id"]: step for step in after["steps"]}
        if project is not None:
            before, after = project(before), project(after)
        changes = []
        old_steps = {step["id"]: step for step in before["steps"]} if before else {}
        new_steps = {step["id"]: step for step in after["steps"]}
        for step_id, step in new_steps.items():
            previous = old_steps.get(step_id)
            if previous is None:
                changes.append({"id": step_id, "action": "added", "status": step["status"]})
            else:
                fields = {
                    key: {"before": copy.deepcopy(previous.get(key)), "after": copy.deepcopy(step.get(key))}
                    for key in ("description", "status", "evidence_refs", "evidence_ids", "source_refs")
                    if previous.get(key) != step.get(key)
                }
                if fields:
                    changes.append({"id": step_id, "action": "changed", "fields": fields})
                elif raw_old[step_id].get("evidence_refs") != raw_new[step_id].get("evidence_refs"):
                    # Re-completion can bind the same ID to a new human-edited version.
                    changes.append({"id": step_id, "action": "changed", "evidence_version_changed": True})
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

    def propose(self, args: dict, *, operation: Literal["create", "update"] | None = None) -> dict:
        # The trusted host can still install/patch a plan through the shared
        # API. Model-facing tools always select an explicit operation.
        if operation == "create" and self.plan is not None:
            raise PlanValidationError(
                "A plan already exists. Use agent__update_plan to modify it. No changes were applied."
            )
        if operation == "update" and self.plan is None:
            raise PlanValidationError(
                "No plan exists yet. Use agent__create_plan with goal and complete steps. "
                "No changes were applied."
            )
        if operation is not None and isinstance(args, dict) and {"evidence_refs", "evidence_ids", "source_refs"}.intersection(args):
            raise PlanValidationError(
                "Use agent__complete_plan_step with step_id, evidence_ids and source_refs "
                "to complete or re-complete a step. No changes were applied."
            )
        if operation is not None and isinstance(args, dict) and isinstance(args.get("steps"), list):
            if any(isinstance(step, dict) and (
                step.get("status") == "completed" or {"evidence_refs", "evidence_ids", "source_refs"}.intersection(step)
            ) for step in args["steps"]):
                raise PlanValidationError(
                    "Create/update plan cannot set completed or evidence links. "
                    "Use agent__complete_plan_step with step_id, evidence_ids and source_refs "
                    "after creating the step. No changes were applied."
                )
        if operation == "create" and isinstance(args, dict) and set(args) - {"goal", "steps"}:
            raise ValueError("Create plan accepts only goal and steps; omit remove_step_ids.")
        if not isinstance(args, dict) or set(args) - {"goal", "steps", "remove_step_ids"}:
            raise ValueError("update_plan erwartet goal, steps oder remove_step_ids.")
        if self.plan is None:
            missing = [field for field in ("goal", "steps") if field not in args]
            details = _missing_step_fields(args.get("steps"), set())
            if missing or details:
                raise PlanValidationError(
                    "No plan exists yet. Initial plan requires goal and complete steps. "
                    "Every step requires id, description and status. "
                    "No changes were applied; retry with a complete plan.",
                    **({"missing_fields": missing} if missing else {}), **details,
                )
            if args.get("remove_step_ids", []) != []:
                raise ValueError("Initial plan cannot remove steps; omit remove_step_ids or pass [].")
            candidate = self._validate_plan({"goal": args["goal"], "steps": args["steps"]})
        else:
            if not args:
                raise ValueError("update_plan erwartet goal, steps oder remove_step_ids.")
            details = _missing_step_fields(args.get("steps"), {step["id"] for step in self.plan["steps"]})
            if details:
                raise PlanValidationError(
                    "New plan steps require id, description and status. "
                    "Only existing steps can be patched by id. "
                    "No changes were applied; retry with the missing fields.",
                    **details,
                )
            candidate = copy.deepcopy(self.plan)
            if "goal" in args:
                candidate["goal"] = args["goal"]
            seen = set()
            for patch in args.get("steps", []):
                if (not isinstance(patch, dict) or "id" not in patch
                        or set(patch) - {"id", "description", "status", "evidence_refs"}):
                    raise ValueError("Planschritt braucht id sowie optionale description/status.")
                sid = patch["id"]
                if sid in seen:
                    raise ValueError("Doppelte Planschritt-ID.")
                seen.add(sid)
                old = next((v for v in candidate["steps"] if v["id"] == sid), None)
                if old is None:
                    if not {"id", "description", "status"} <= set(patch):
                        raise ValueError("Neuer Planschritt braucht description und status.")
                    candidate["steps"].append(copy.deepcopy(patch))
                else:
                    old.update({k: v for k, v in patch.items() if k != "id"})
            remove = args.get("remove_step_ids", [])
            if not isinstance(remove, list) or len(remove) != len(set(remove)) or any(
                not isinstance(x, str) for x in remove
            ):
                raise ValueError("Invalid remove_step_ids.")
            candidate["steps"] = [s for s in candidate["steps"] if s["id"] not in remove]
            candidate = self._validate_plan(candidate)
        return candidate

    def propose_completion(self, args: dict) -> dict:
        """Complete an existing step or replace its evidence links atomically."""
        if self.plan is None:
            raise PlanValidationError(
                "No plan exists yet. Use agent__create_plan first. No changes were applied."
            )
        if not isinstance(args, dict) or set(args) - {"step_id", "evidence_refs"}:
            raise PlanValidationError(
                "complete_plan_step accepts only step_id and evidence_refs (a list, optionally empty)."
            )
        if "step_id" not in args:
            raise PlanValidationError("complete_plan_step requires step_id.", missing_fields=["step_id"])
        step_id = args["step_id"]
        if not isinstance(step_id, str) or not _ID.fullmatch(step_id):
            raise PlanValidationError("Invalid step_id. Use an existing plan step ID.")
        candidate = copy.deepcopy(self.plan)
        step = next((item for item in candidate["steps"] if item["id"] == step_id), None)
        if step is None:
            raise PlanValidationError("Unknown step_id. Use an existing plan step ID.")
        step["status"] = "completed"
        step["evidence_refs"] = args.get("evidence_refs", [])
        return self._validate_plan(candidate)

    def update(self, args):
        candidate = self.propose(args)
        result = self.plan_response(self.plan, candidate)
        self.plan = candidate
        return result


CREATE_PLAN_TOOL_NAME = "agent__create_plan"
PLAN_TOOL_NAME = "agent__update_plan"
COMPLETE_PLAN_STEP_TOOL_NAME = "agent__complete_plan_step"
PLAN_TOOL_NAMES = frozenset({CREATE_PLAN_TOOL_NAME, PLAN_TOOL_NAME, COMPLETE_PLAN_STEP_TOOL_NAME})


def _plan_parameters(*, create: bool) -> dict:
    properties = {
        "goal": {"type": "string", "maxLength": MAX_PLAN_GOAL_LENGTH},
        "steps": {
            "type": "array", "minItems": 1, "maxItems": MAX_PLAN_STEPS,
            "items": {
                "type": "object", "additionalProperties": False,
                "required": list(_STEP_FIELDS) if create else ["id"],
                "properties": {
                    "id": {"type": "string", "maxLength": 80},
                    "description": {"type": "string", "maxLength": MAX_PLAN_DESCRIPTION_LENGTH},
                    "status": {"type": "string", "enum": ["pending", "in_progress", "blocked", "skipped"]},
                },
            },
        },
    }
    if not create:
        properties["remove_step_ids"] = {"type": "array", "items": {"type": "string"}}
    return {"type": "object", "additionalProperties": False,
            "required": ["goal", "steps"] if create else [], "properties": properties}


CREATE_PLAN_TOOL = {
    "type": "function",
    "function": {
        "name": CREATE_PLAN_TOOL_NAME,
        "description": (
            "Create the current task's plan only if no plan exists (plan is null). "
            "Provide goal and every step with id, description and status. "
            "If a plan already exists, use agent__update_plan instead. "
            "Use agent__complete_plan_step to finish a step, not status=completed here. "
            "Errors do not change the plan. Correct reported missing fields before retrying. "
            "Plan is reset for each new user task; evidences stay in this session."
        ),
        "parameters": _plan_parameters(create=True),
    },
}

PLAN_TOOL = {
    "type": "function",
    "function": {
        "name": PLAN_TOOL_NAME,
        "description": (
            "Modify an existing plan for the current task only. If plan is null, use "
            "agent__create_plan first. Partial updates are only allowed for existing steps: "
            "patch by id (e.g. id and status); new steps require id, description and status. "
            "Use remove_step_ids to remove steps. To complete a step or link its evidence, "
            "use agent__complete_plan_step instead. Errors do not change the plan. "
            "Correct reported missing fields before retrying. "
            "Plan is reset for each new user task; evidences stay in this session."
        ),
        "parameters": _plan_parameters(create=False),
    },
}

COMPLETE_PLAN_STEP_TOOL = {
    "type": "function",
    "function": {
        "name": COMPLETE_PLAN_STEP_TOOL_NAME,
        "description": (
            "Mark one existing plan step completed. Supply its step_id. "
            "Prefer saving evidence for the result with agent__add_evidence first, "
            "wait for acceptance, then pass the evidence_id returned by that tool in "
            "evidence_ids in a separate model response. Do not pass an E-version reference. "
            "For steps whose result is directly contained in a tool response, pass its "
            "registered S reference in source_refs instead. Both lists may be combined. "
            "Example: {\"step_id\": \"calculate_energy\", \"evidence_ids\": [\"energy_calculation\"]}. "
            "For a data retrieval step: {\"step_id\": \"fetch_history\", \"source_refs\": [\"S1\"]}. "
            "Both lists may be omitted or empty, but evidence-backed completion is recommended. "
            "Call again for the same step to improve its evidence links; the supplied "
            "lists replace all previous links (maximum 16 links combined). "
            "Referenced findings stay protected for the rest of the task. "
            "Errors do not change the plan."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["step_id"],
            "properties": {
                "step_id": {
                    "type": "string", "maxLength": 80,
                    "description": "ID of an existing plan step.",
                },
                "evidence_ids": {
                    "type": "array", "maxItems": MAX_PLAN_EVIDENCE_REFS,
                    "uniqueItems": True, "items": {"type": "string", "maxLength": 80,
                                                    "pattern": "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$"},
                    "default": [],
                    "description": "IDs of saved, accepted findings (evidence_id from add/update_evidence), "
                    "not E-version references. Omit or pass [] for no findings.",
                },
                "source_refs": {
                    "type": "array", "maxItems": MAX_PLAN_EVIDENCE_REFS,
                    "uniqueItems": True, "items": {"type": "string", "pattern": "^S[1-9][0-9]{0,4}$"},
                    "default": [],
                    "description": "Registered successful tool-result S references. "
                    "Omit or pass [] for no direct tool results.",
                },
            },
        },
    },
}
