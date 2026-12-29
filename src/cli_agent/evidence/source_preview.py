"""Deterministic bounded previews of already authorized source snapshots."""
from __future__ import annotations

import json

MAX_PREVIEW_BYTES = 4096
MAX_PREVIEW_ROWS = 5
_MAX_PREVIEW_DEPTH = 8
_MAX_PREVIEW_ITEMS = 256
_MAX_SAMPLE_DESCRIPTIONS = 16


def _prefix(text: str, limit: int = MAX_PREVIEW_BYTES) -> str:
    return text[:limit].encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def source_preview(content: str) -> dict:
    """A complete small snapshot or an explicitly partial, non-executing view.

    Sample nested JSON arrays without consulting artifact paths. Keep the
    first five items of each array, bounded object structure and text. For
    other text use a bounded prefix (at most five physical lines). Never infer a statistic or reinterpret sampled rows as full data.
    """
    sampled_arrays: list[dict] = []
    remaining = _MAX_PREVIEW_ITEMS
    truncated = False

    def sample(value, pointer="", depth=0):
        nonlocal remaining, truncated
        remaining -= 1
        if remaining < 0 or depth > _MAX_PREVIEW_DEPTH:
            truncated = True
            return {"$preview_omitted": True}
        if isinstance(value, list):
            # Preserve a modest scalar column schema when present; don't
            # mistake its width for the number of dataset records.
            schema_columns = pointer.rsplit("/", 1)[-1] == "columns" and all(
                isinstance(column, str) for column in value)
            count = min(len(value), 64 if schema_columns else MAX_PREVIEW_ROWS)
            result = []
            for i, item in enumerate(value[:count]):
                if remaining <= 0:
                    break
                result.append(sample(item, f"{pointer}/{i}", depth + 1))
            if len(value) > len(result):
                truncated = True
                if len(sampled_arrays) < _MAX_SAMPLE_DESCRIPTIONS:
                    sampled_arrays.append({"json_pointer": _prefix(pointer, 256),
                                           "total_items": len(value), "sampled_items": len(result)})
            return result
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if remaining <= 0 or len(key) > 256:
                    truncated = True
                    break
                segment = key.replace("~", "~0").replace("/", "~1")
                result[key] = sample(item, f"{pointer}/{segment}", depth + 1)
            return result
        if isinstance(value, str):
            prefix = _prefix(value)
            truncated |= prefix != value
            return prefix
        return value

    # JSON may be large; only the retained snapshot is parsed. The registry's
    # 16 MiB storage limit bounds the work. Invalid/deep JSON falls back to text.
    if content.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(content)
            preview = json.dumps(sample(value), ensure_ascii=False, allow_nan=False)
            prefix = _prefix(preview)
            if truncated or prefix != preview or len(content.encode("utf-8")) > MAX_PREVIEW_BYTES:
                return {"content": prefix, "content_mode": "preview", "original_chars": len(content),
                        "preview_format": "json" if prefix == preview else "json_prefix",
                        **({"sampled_arrays": sampled_arrays} if sampled_arrays else {})}
            return {"content": content, "content_mode": "full"}
        except (ValueError, RecursionError, UnicodeError, OverflowError):
            pass

    # A line-oriented prefix avoids slicing arbitrary CSV/Markdown/JSONL into
    # more than five physical lines. A CSV line is not asserted to be a row
    # when records contain embedded newlines.
    lines = _prefix(content).splitlines(keepends=True)
    prefix = "".join(lines[:MAX_PREVIEW_ROWS])
    if prefix != content:
        return {"content": prefix, "content_mode": "preview", "original_chars": len(content),
                "preview_format": "text_prefix"}
    return {"content": content, "content_mode": "full"}
