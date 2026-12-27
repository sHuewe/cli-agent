"""Strict, closed registry of configurable, read-only built-in MCP sources.

Selecting a built-in does not let a project choose an executable, credentials
outside admin policy, or arbitrary Python imports.
"""
from __future__ import annotations

import re
from typing import Any

from cli_agent.settings.config import McpServerConfig, _bool_value, _vector_config

BUILTIN_KNOWLEDGE_KINDS = frozenset({"okf", "chromadb", "lancedb"})


def builtin_knowledge_config(values: dict[str, Any]) -> McpServerConfig:
    name = values.get("name")
    kind = values.get("builtin")
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", name)
            or name.casefold() in {"os", "data", "python", "knowledge_reentry", "image_extraction"}):
        raise ValueError("Built-in Knowledge MCP name is invalid or reserved.")
    if not isinstance(kind, str) or kind not in BUILTIN_KNOWLEDGE_KINDS:
        raise ValueError("Unknown built-in Knowledge MCP type.")
    if set(values) - {"name", "builtin", "main_enabled", "config"}:
        raise ValueError("Built-in Knowledge MCP accepts only name, builtin, main_enabled and config.")
    config = values.get("config")
    validate_source_options(kind, config)
    return McpServerConfig(
        name=name, transport="knowledge_builtin", built_in=True, builtin_kind=kind,
        main_enabled=_bool_value(values, "main_enabled", False, section=f"MCP server {name!r}"),
        config=config,
    )


def _text(config, key, *, default=None):
    value = config.get(key, default)
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"Knowledge source {key} must be nonempty text.")
    return value


def vector_options(kind, config):
    """Reuse the existing validated embedding-provider and query options."""
    embedding = config.get("embedding")
    if not isinstance(embedding, dict) or set(embedding) - {"provider", "model", "base_url", "api_key_env"}:
        raise ValueError("Knowledge source embedding must be a table with provider/model/base_url/api_key_env.")
    if not {"provider", "model", "base_url"}.issubset(embedding):
        raise ValueError("Knowledge source embedding requires provider, model and base_url.")
    source = _text(config, "collection" if kind == "chromadb" else "table")
    return _vector_config({
        "backend": "chroma", "database": _text(config, "database"), "collection": source,
        "search_limit": config.get("search_limit", 5), **embedding,
    }, has_okf=False)


def validate_source_options(kind, config):
    if not isinstance(config, dict):
        raise ValueError("Built-in Knowledge MCP requires a config table.")
    if kind == "okf":
        if set(config) - {"repository", "max_read_bytes", "max_index_entries"}:
            raise ValueError("Unknown OKF MCP configuration options.")
        _text(config, "repository")
        for key, default, upper in (("max_read_bytes", 256_000, 2_560_000), ("max_index_entries", 50, 500)):
            value = config.get(key, default)
            if type(value) is not int or not 1 <= value <= upper:
                raise ValueError(f"OKF MCP {key} must be between 1 and {upper}.")
        return
    allowed = {"database", "embedding", "search_limit"}
    if kind == "chromadb":
        allowed.add("collection")
    elif kind == "lancedb":
        allowed.update({"table", "id_column", "text_column", "vector_column", "source_column"})
    else:
        raise ValueError("Unknown built-in Knowledge MCP type.")
    if set(config) - allowed:
        raise ValueError("Unknown vector MCP configuration options.")
    vector_options(kind, config)
    if kind == "lancedb":
        columns = [_text(config, key, default=default) for key, default in (
            ("id_column", "id"), ("text_column", "content"), ("vector_column", "vector"),
        )]
        if "source_column" in config:
            columns.append(_text(config, "source_column"))
        if len(set(columns)) != len(columns):
            raise ValueError("LanceDB columns must be distinct.")
