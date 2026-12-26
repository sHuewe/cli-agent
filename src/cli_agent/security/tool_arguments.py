"""Validate the product-owned tool argument envelope before any effect."""
from __future__ import annotations

import json
from typing import Any


def _reject_json_constant(_: str) -> None:
    raise ValueError("Non-JSON numeric constant.")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key.")
        result[key] = value
    return result


def parse_tool_arguments(raw: Any) -> dict[str, Any]:
    """Accept an object or JSON object text, never coerce falsy values to one.

    Native/SDK model adapters may supply already-decoded dictionaries. Their
    contents still require the appropriate product tool's schema and policy
    checks. JSON text is decoded without ambiguous duplicate keys or the
    non-JSON NaN/Infinity extensions. Errors contain no argument payload.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw, parse_constant=_reject_json_constant,
                             object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            raise ValueError("The tool call has no valid JSON arguments.") from None
    if not isinstance(raw, dict):
        raise ValueError("Tool arguments must be a JSON object.")
    return raw
