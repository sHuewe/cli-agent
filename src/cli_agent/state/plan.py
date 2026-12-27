"""Product-only, task-local planning state; no Evidence dependency."""
from __future__ import annotations

import copy
import re
from typing import Any

MAX_PLAN_STEPS = 16
MAX_PLAN_GOAL_LENGTH = 300
MAX_PLAN_DESCRIPTION_LENGTH = 320
_PLAN_STATUSES = frozenset({"pending", "in_progress", "completed", "blocked", "skipped"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}\Z")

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
        if not isinstance(step, dict) or set(step) != {
            "id", "description", "status",
        }:
            raise ValueError("Plan step requires exactly id, description and status.")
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

    def propose(self, args: dict) -> dict:
        if not isinstance(args, dict) or not args or set(args) - {"goal", "steps", "remove_step_ids"}:
            raise ValueError("update_plan erwartet goal, steps oder remove_step_ids.")
        if self.plan is None:
            if set(args) != {"goal", "steps"}:
                raise ValueError("Initial plan requires goal and complete steps.")
            candidate = self._validate_plan(args)
        else:
            candidate = copy.deepcopy(self.plan)
            if "goal" in args:
                candidate["goal"] = args["goal"]
            seen = set()
            for patch in args.get("steps", []):
                if (not isinstance(patch, dict) or "id" not in patch
                        or set(patch) - {"id", "description", "status"}):
                    raise ValueError("Planschritt braucht id sowie optionale description/status.")
                sid = patch["id"]
                if sid in seen:
                    raise ValueError("Doppelte Planschritt-ID.")
                seen.add(sid)
                old = next((v for v in candidate["steps"] if v["id"] == sid), None)
                if old is None:
                    if set(patch) != {"id", "description", "status"}:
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

    def update(self, args):
        candidate = self.propose(args)
        result = self.plan_response(self.plan, candidate)
        self.plan = candidate
        return result


PLAN_TOOL_NAME = "agent__update_plan"

PLAN_TOOL = {
    "type": "function",
    "function": {
        "name": PLAN_TOOL_NAME,
        "description": (
            "Create or patch only the current task's plan. Initially provide goal and "
            "complete steps (id, description, status). On later calls patch steps by id "
            "(e.g. only id and status); new steps need description and status. "
            "Plan is reset for each new user task; evidences stay in this session."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": [],
            "properties": {
                "goal": {"type": "string", "maxLength": MAX_PLAN_GOAL_LENGTH},
                "steps": {
                    "type": "array", "minItems": 1, "maxItems": MAX_PLAN_STEPS,
                    "items": {
                        "type": "object", "additionalProperties": False,
                        "required": ["id"],
                        "properties": {
                            "id": {"type": "string", "maxLength": 80},
                            "description": {"type": "string", "maxLength": MAX_PLAN_DESCRIPTION_LENGTH},
                            "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "blocked", "skipped"]},
                        },
                    },
                },
                "remove_step_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
}
