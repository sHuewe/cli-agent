"""Canonical argument forms and narrowly scoped repairs for select_data."""

from __future__ import annotations

from typing import Any


def normalize_columns(value: Any) -> Any:
    return [value] if isinstance(value, str) else value


def normalize_sort_by(value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"column"} and isinstance(value["column"], str):
        return [value["column"]]
    return normalize_columns(value)


def normalize_filters(value: Any) -> Any:
    if isinstance(value, dict) and {"column", "op"} <= set(value) <= {"column", "op", "value"}:
        return [value]
    return value


def omit_null_default(schema: dict[str, Any]) -> None:
    """Optional fields are represented by omission in the advertised schema."""
    if schema.get("default") is None:
        schema.pop("default", None)


def is_builtin_select_data(server: Any, original_name: str) -> bool:
    return (getattr(server, "built_in", False) is True
            and getattr(server, "name", None) == "data"
            and original_name == "select_data")


def normalize_select_data_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Repair only unambiguous forms; never change paths or discard unknown fields.

    The caller must validate the returned object against the registered schema
    before approval or execution. Explicit null for formerly nullable optional
    fields is equivalent to omission.
    """
    normalized = dict(arguments)
    for field in ("columns", "filters", "sort_by", "records_path", "limit"):
        if normalized.get(field) is None:
            normalized.pop(field, None)
    for field, normalize in (("columns", normalize_columns), ("sort_by", normalize_sort_by),
                             ("filters", normalize_filters)):
        if field in normalized:
            normalized[field] = normalize(normalized[field])
    return normalized


def select_data_validation_hint(error: str) -> str:
    """Fixed schema hints, never reflective of model-controlled values."""
    hints = {
        "path": 'Use path as the exact workspace_path from the source result.',
        "table_index": "table_index must be an integer; use it only for Markdown tables.",
        "columns": 'columns must be a nonempty array of column names, e.g. ["time", "value"].',
        "filters": 'filters must be an array of objects, e.g. [{"column":"value","op":"gt","value":0}].',
        "sort_by": 'sort_by must be an array of column names, e.g. ["value"]. Use descending=true separately.',
        "descending": "descending must be a JSON boolean (true or false).",
        "records_path": "Omit records_path for a unique JSON table; otherwise copy the exact pointer for that file.",
        "limit": "limit must be an integer between 1 and 1000000; omit it to keep all matching rows.",
    }
    # The guard exposes only its bounded schema location, not input values.
    for field, hint in hints.items():
        prefix = f"schema_path=$.properties.{field}"
        if any(prefix + suffix in error for suffix in (".", "[", ")")):
            return hint
    if "schema_path=$.$defs.SelectDataFilter" in error:
        return hints["filters"]
    return ('Use the declared parameters. Example: {"path":"<workspace_path>",'
            '"sort_by":["value"],"descending":true,"limit":3}.')
