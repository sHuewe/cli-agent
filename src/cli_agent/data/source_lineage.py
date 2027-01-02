"""Provenance of successful calls to the trusted built-in Data worker.

The host uses the admitted call envelope of known built-in operations: each
reads the specified input(s) before returning success. No external MCP result
can nominate a parent source, and no new filesystem reads are performed.
"""
from __future__ import annotations

import json
from typing import Any

from cli_agent.evidence.lineage import MAX_LINEAGE_PARAMETER_BYTES

# Explicit contract with the built-in tools, including semantically relevant
# defaults. Do not interpret arbitrary external tool arguments as paths.
_SINGLE_DEFAULTS: dict[str, dict[str, Any]] = {
    "inspect_json": {},
    "inspect_schema": {"table_index": 0, "distinct_values_limit": 20},
    "preview_data": {"table_index": 0, "sample_rows": 5, "offset": 0},
    "select_data": {"table_index": 0, "columns": None, "filters": None, "sort_by": None, "descending": False, "limit": None},
    "value_counts": {"table_index": 0, "filters": None, "limit": 50},
    "aggregate_data": {"table_index": 0, "group_by": None, "filters": None, "sort_by": None, "descending": False},
    "export_data": {"table_index": 0},
    "derive_columns": {},
    "resample_data": {"time_column": None},
    "describe_data": {"columns": None, "time_column": None},
    "analyze_intervals": {},
    "integrate_data": {"method": "trapezoid", "time_unit": "hours"},
}
_MULTI_DEFAULTS: dict[str, dict[str, Any]] = {
    "join_data": {"direction": "exact", "how": "inner", "tolerance_seconds": None},
    "concat_data": {"sort_by": None, "unique_by": None, "keep": "first"},
}


def data_source_lineage(state, server_config, original_name: str, arguments: dict,
                        *, permitted_artifacts: set[str] | None = None) -> dict:
    """Resolve inputs against the run's already authorized artifact sources.

    Call only after success. An ordinary workspace file, missing source or
    ambiguous registration is explicitly untracked; never invent lineage.
    Omitted pointer means automatic selection, not the declared output pointer.
    """
    if not getattr(server_config, "built_in", False) or server_config.name != "data":
        return {}
    if original_name not in _SINGLE_DEFAULTS and original_name not in _MULTI_DEFAULTS:
        return {}
    defaults = _SINGLE_DEFAULTS.get(original_name, _MULTI_DEFAULTS.get(original_name, {}))
    if original_name in _MULTI_DEFAULTS:
        inputs = arguments.get("sources", [])
        parameters = {**defaults, **{k: v for k, v in arguments.items() if k != "sources"}}
    else:
        inputs = [{"path": arguments.get("path"), "records_path": arguments.get("records_path")}]
        parameters = {**defaults, **{k: v for k, v in arguments.items() if k not in {"path", "records_path"}}}
    by_path: dict[str, list[str]] = {}
    for key, source in state.tool_results.items():
        path = source.get("workspace_path")
        ref = source.get("source_ref")
        if (isinstance(path, str) and isinstance(ref, str) and not source.get("artifact_expired")
                and (permitted_artifacts is None or key in state.source_payloads)
                and (permitted_artifacts is None or path in permitted_artifacts)):
            by_path.setdefault(path, []).append(ref)
    parents: list[str] = []
    input_parameters = []
    complete = True
    for item in inputs:
        path = item.get("path")
        matches = by_path.get(path, []) if isinstance(path, str) else []
        ref = matches[0] if len(matches) == 1 else None
        if ref is None:
            complete = False
        elif ref not in parents:
            parents.append(ref)
        selection = {"source_ref": ref}
        if original_name != "inspect_json":
            selection["json_pointer"] = item.get("records_path")
        if original_name == "join_data":
            selection.update({"alias": item.get("alias"), "time_column": item.get("time_column", "timestamp"),
                              "value_column": item.get("value_column", "value")})
        input_parameters.append(selection)
    parameters["inputs"] = input_parameters
    # The operation contract is bounded independently of result and snapshot
    # limits. Don't store paths, inline payloads, or silently truncate values.
    try:
        encoded = json.dumps(parameters, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-8")) > MAX_LINEAGE_PARAMETER_BYTES:
            raise ValueError("Oversized parameters")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        parameters = {"parameters_unavailable": True}
        complete = False
    return {"parent_source_refs": parents, "operation_parameters": parameters, "lineage_complete": complete}
