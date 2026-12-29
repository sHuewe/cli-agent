"""Bounded, host-supplied source relationships; no artifact or tool dependencies."""
from __future__ import annotations

import json
from typing import Any

MAX_LINEAGE_PARENTS = 32
MAX_LINEAGE_PARAMETER_BYTES = 8192
MAX_VALIDATION_LINEAGE_SOURCES = 64
LINEAGE_FIELDS = ("parent_source_refs", "operation_parameters", "lineage_complete")


def lineage_metadata(metadata: dict[str, Any], registered_refs: set[str]) -> dict[str, Any]:
    """Normalize only trusted registration data, never fields from an LLM proposal."""
    if not any(key in metadata for key in LINEAGE_FIELDS):
        return {}
    parents = metadata.get("parent_source_refs", [])
    if (not isinstance(parents, list) or len(parents) > MAX_LINEAGE_PARENTS
            or any(not isinstance(ref, str) or ref not in registered_refs for ref in parents)
            or len(set(parents)) != len(parents)):
        raise ValueError("Source lineage requires distinct, already registered parent references.")
    parameters = metadata.get("operation_parameters", {})
    if not isinstance(parameters, dict):
        raise ValueError("Source lineage operation parameters must be an object.")
    try:
        encoded = json.dumps(parameters, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-8")) > MAX_LINEAGE_PARAMETER_BYTES:
            raise ValueError("Source lineage parameters exceed the size limit.")
        parameters = json.loads(encoded)
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError("Invalid or oversized source lineage parameters.") from exc
    complete = metadata.get("lineage_complete", True)
    if not isinstance(complete, bool):
        raise ValueError("Source lineage completeness must be a boolean.")
    return {"parent_source_refs": list(parents), "operation_parameters": parameters,
            "lineage_complete": complete}


def expand_lineage(roots, registry: dict, *, strict: bool = False,
                   max_sources: int | None = None) -> list[dict]:
    """Return direct sources first, then their unique ancestors in stable order.

    Registration only accepts existing parents (so forward edges/cycles cannot
    be created). On restore or eviction, missing/ambiguous ancestors are never
    silently used in validation. Non-strict consumers only see retained sources.
    """
    by_ref: dict[str, dict | None] = {}
    for key, source in registry.items():
        ref = source.get("source_ref")
        if isinstance(ref, str):
            by_ref[ref] = None if ref in by_ref else {**source, "call_id": key}
    result: list[dict] = []
    seen: set[str] = set()
    pending = list(roots)
    index = 0
    while index < len(pending):
        source = pending[index]
        index += 1
        key = source["call_id"]
        if key in seen:
            continue
        if max_sources is not None and len(result) >= max_sources:
            raise ValueError("Source lineage exceeds the validation source limit.")
        seen.add(key)
        result.append(source)
        parents = source.get("parent_source_refs", [])
        if not isinstance(parents, list) or len(parents) > MAX_LINEAGE_PARENTS:
            if strict:
                raise ValueError("Invalid source lineage.")
            continue
        for ref in parents:
            parent = by_ref.get(ref) if isinstance(ref, str) else None
            if parent is None:
                if strict:
                    raise ValueError("A source lineage parent is unavailable.")
                continue
            pending.append(parent)
    if strict:
        # Bounded by max_sources for validation. Detect corrupt imported cycles.
        graph = {source["source_ref"]: source.get("parent_source_refs", []) for source in result}
        waiting = set(graph)
        while waiting:
            ready = {ref for ref in waiting if not any(parent in waiting for parent in graph[ref])}
            if not ready:
                raise ValueError("Cyclic source lineage.")
            waiting.difference_update(ready)
    return result
