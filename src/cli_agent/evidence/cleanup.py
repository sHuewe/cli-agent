"""Deterministic, atomic evidence cleanup independent of planning."""
from __future__ import annotations

import copy
from typing import Any

def _validate_statement(value: Any) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 1200:
        raise ValueError("Cleanup statement must contain 1-1200 characters.")


def apply_cleanup_delta(state: Any, delta: Any, *, readonly_ids: frozenset[str] = frozenset()) -> bool:
    """Validate the WHOLE delta and atomically commit it, or change nothing."""
    if not isinstance(delta, dict) or set(delta) != {"remove", "update", "merge"}:
        raise ValueError("Cleanup JSON must have exactly remove, update, merge.")
    if any(not isinstance(delta[k], list) or len(delta[k]) > 64
           for k in ("remove", "update", "merge")):
        raise ValueError("Invalid cleanup operation list.")
    before = state.evidences
    candidate = copy.deepcopy(before)
    involved: set[str] = set()

    def claim(evidence_id: Any) -> None:
        if not isinstance(evidence_id, str) or evidence_id not in before:
            raise ValueError("Unknown evidence id in cleanup.")
        if evidence_id in readonly_ids:
            raise ValueError("Read-only evidence cannot participate in cleanup.")
        if evidence_id in involved:
            raise ValueError("Evidence appears in multiple cleanup operations.")
        involved.add(evidence_id)

    for operation in delta["remove"]:
        if (not isinstance(operation, dict)
                or set(operation) != {"id", "reason"}
                or not isinstance(operation["reason"], str)
                or not operation["reason"].strip()
                or len(operation["reason"]) > 500):
            raise ValueError("Invalid remove operation.")
        claim(operation["id"])
        candidate.pop(operation["id"])

    for operation in delta["update"]:
        if not isinstance(operation, dict) or set(operation) != {"id", "statement"}:
            raise ValueError("Invalid update operation.")
        claim(operation["id"])
        _validate_statement(operation["statement"])
        if candidate[operation["id"]]["statement"] != operation["statement"]:
            candidate[operation["id"]].pop("validation_status", None)
        candidate[operation["id"]]["statement"] = operation["statement"]

    for operation in delta["merge"]:
        if not isinstance(operation, dict) or set(operation) != {
            "target_id", "source_ids", "statement"
        }:
            raise ValueError("Invalid merge operation.")
        target_id, source_ids = operation["target_id"], operation["source_ids"]
        if (not isinstance(source_ids, list) or not 1 <= len(source_ids) <= 63
                or len(set(str(i) for i in source_ids)) != len(source_ids)):
            raise ValueError("Invalid merge sources.")
        claim(target_id)
        for evidence_id in source_ids:
            claim(evidence_id)
        _validate_statement(operation["statement"])
        target = candidate[target_id]
        sources = list(target["tool_calls"])
        seen_calls = {s["call_id"] for s in sources}
        for evidence_id in source_ids:
            item = candidate[evidence_id]
            if state.merge_key(item) != state.merge_key(target):
                raise ValueError("Merge requires compatible evidence records.")
            for source in item["tool_calls"]:
                if source["call_id"] not in seen_calls:
                    sources.append(copy.deepcopy(source))
                    seen_calls.add(source["call_id"])
            candidate.pop(evidence_id)
        if len(sources) > 16:
            raise ValueError("Merged evidence exceeds 16 source references.")
        target["tool_calls"] = sources
        target["statement"] = operation["statement"]
        target.pop("validation_status", None)

    state._check_budget(candidate)
    if candidate == before:
        return False
    state.evidences = candidate
    return True
