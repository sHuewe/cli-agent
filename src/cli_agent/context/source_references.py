"""Expose stable references for existing context without changing its trust level."""
from __future__ import annotations

from typing import Any


def reference_context_catalog(state: Any, payload: dict) -> list[dict]:
    result = []
    kinds = {
        "mcp_server_instructions": "mcp_instructions",
        "retrieved_okf_knowledge": "okf_knowledge",
        "retrieved_chroma_knowledge": "chroma_knowledge",
        "retrieved_knowledge": "knowledge",
        "planning_skill_resources": "skill_resource",
        "local_reference_file": "file",
        "local_reference_files": "file",
        "web_contexts": "web",
        "python_reference_contexts": "sdk",
        "application_context": "application",
    }

    def add(kind, path, value, label):
        ref = state.register_context(kind, label, value)
        if ref:
            result.append({"source_ref": ref, "path": path, "kind": kind})

    for key, value in payload.items():
        if key in {"available_image_refs", "knowledge_assessment"}:
            continue  # Archive metadata is not evidence.
        kind = kinds.get(key, key)
        if key == "mcp_server_instructions":
            for name, instructions in value.items():
                add(kind, [key, name], instructions, name)
        elif isinstance(value, list):
            for index, entry in enumerate(value):
                label = str(index)
                if isinstance(entry, dict):
                    label = str(next((entry[field] for field in
                                      ("workspace_path", "requested_url", "url", "name", "description", "concept", "id", "tool")
                                      if entry.get(field)), index))
                if key == "image_extractions":
                    kind = "image_extraction"
                    label = ",".join(entry["image_refs"])
                add(kind, [key, index], entry, label)
        else:
            label = str(value.get("workspace_path", key)) if isinstance(value, dict) else key
            add(kind, [key], value, label)
    return result


def skill_context_catalog(state: Any, manager: Any) -> list[dict]:
    result = []

    def add(kind, skill, label, value):
        ref = state.register_context(kind, skill + "/" + label, value)
        if ref:
            result.append({"source_ref": ref, "kind": kind, "skill": skill, "name": label})

    for name, instructions in manager.active.items():
        add("skill_rules", name, "SKILL.md", instructions)
        if name in manager._config:
            add("skill_config", name, "configuration", manager._config[name])
        for label, value in manager._active_context_files.get(name, {}).items():
            add("skill_context", name, label, value)
        for label, value in manager._preloaded_resources.get(name, {}).items():
            add("skill_resource", name, label, value)
    # Metadata-only resource catalogs do not authorize citing unseen contents.
    return result
