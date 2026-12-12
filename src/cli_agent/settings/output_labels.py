"""Output labeling policy and data-only provenance, independent of the model."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from cli_agent import __version__

MODES = ("none", "sidecar", "inline")
SIDECAR_SUFFIX = ".ai-meta.json"
SCHEMA = "cli-agent.ai-output.v1"


def validate_mode(value: object) -> str:
    if not isinstance(value, str) or value not in MODES:
        raise ValueError("AI output label must be none, sidecar or inline.")
    return value


def parse_output_policy(values: object, key: str) -> str:
    if not isinstance(values, dict) or set(values) - {key}:
        raise ValueError(f"[output] must contain only {key}.")
    return validate_mode(values.get(key, "none"))


def effective_mode(user: str, minimum: str, override: str | None = None) -> str:
    requested = validate_mode(user if override is None else override)
    return MODES[max(MODES.index(requested), MODES.index(validate_mode(minimum)))]


def sidecar_path(path: Path) -> Path:
    return path.with_name(path.name + SIDECAR_SUFFIX)


def is_sidecar(path: Path) -> bool:
    return path.name.casefold().endswith(SIDECAR_SUFFIX)


def validate_identity(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise ValueError("AI output labels require a bounded model/provider identifier.")
    if any(not char.isprintable() for char in value):
        raise ValueError("Model/provider identifiers must not contain control characters.")
    return value


def render_output(text: str, path: Path, *, mode: str, response_format: str,
                  model: str, provider: str) -> str:
    # JSON contracts take precedence over the filename (even e.g. result.md).
    if mode != "inline" or response_format == "json" or path.suffix.casefold() not in {".md", ".txt"}:
        return text
    # Encode markup/control-sensitive characters. The full exact requested
    # model/provider ID is also stored in the JSON sidecar.
    safe_model = quote(model, safe="-._~:/@+")
    safe_provider = quote(provider, safe="-._~:/@+")
    line = f"AI-generated content | Model: {safe_model} | Provider: {safe_provider}"
    if path.suffix.casefold() == ".md":
        line = f"> **AI-generated content** — Model: \x60{safe_model}\x60; Provider: \x60{safe_provider}\x60"
    # Preserve a UTF-8 BOM, if the model supplied one, at the beginning.
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    return bom + line + "\n\n" + text.removeprefix("\ufeff")


def metadata(text: str, *, model: str, provider: str) -> str:
    return json.dumps({
        "schema": SCHEMA, "schema_version": 1, "ai_generated": True,
        "generator": "cli-agent", "generator_version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model": model, "provider": provider,
        "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }, ensure_ascii=True, indent=2) + "\n"
