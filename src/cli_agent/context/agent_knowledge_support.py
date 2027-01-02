from __future__ import annotations

import json
from typing import Any


def tool_result_text(result: Any) -> str:
    if getattr(result, "structuredContent", None) is not None:
        return json.dumps(result.structuredContent, ensure_ascii=False)

    parts: list[str] = []
    for item in result.content:
        text = getattr(item, "text", None)
        if text is not None:
            parts.append(text)
    if not parts:
        parts.append(str(result.content))
    prefix = "FEHLER: " if getattr(result, "isError", False) else ""
    return prefix + "\n".join(parts)
