from __future__ import annotations

import json
import posixpath
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from cli_agent.context.agent_knowledge_support import (  # noqa: F401
    EXPECTED_KNOWLEDGE_TOOLS,
    KnowledgeCallKey,
    _knowledge_allowed_calls,
    _knowledge_call_key,
    _knowledge_document,
    _knowledge_result_with_agent_selection,
    _knowledge_result_without_repository_ids,
    _normalize_knowledge_path,
    tool_result_text,
)

DEFAULT_OKF_MAX_TOOL_CALLS = 200
DEFAULT_OKF_MAX_CONCEPT_READS = 180
MAX_PREMATURE_KNOWLEDGE_RETRIES = 2
MAX_KNOWLEDGE_SELECTION_RETRIES = 2

# Provider-native JSON schema is optional. Runtime token validation remains
# authoritative even if the provider silently ignores its response format.
KNOWLEDGE_SELECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "found_content": {"type": "boolean"},
        "selected_okf_tokens": {"type": "array", "items": {"type": "string"}},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "reason_code": {"type": "string", "enum": ["selected", "not_found", "not_applicable"]},
    },
    "required": ["found_content", "selected_okf_tokens", "warnings", "reason_code"],
    "additionalProperties": False,
}


class OkfConfigLike(Protocol):
    """Structural type expected for the optional ``config.okf`` value."""

    repository: str | Path
    max_tool_calls: int
    max_concept_reads: int
    max_read_bytes: int
    max_index_entries: int
    compress_min_chars: int
    required: bool
    best_effort: bool
    structured_selection: bool


@dataclass(frozen=True)
class _OkfOptions:
    repository: Path
    max_tool_calls: int = DEFAULT_OKF_MAX_TOOL_CALLS
    max_concept_reads: int = DEFAULT_OKF_MAX_CONCEPT_READS
    max_read_bytes: int = 256_000
    max_index_entries: int = 200
    compress_min_chars: int = 12_000
    required: bool = True
    best_effort: bool = False
    structured_selection: bool = False


@dataclass
class _KnowledgeRunState:
    seen_calls: set[KnowledgeCallKey] = field(default_factory=set)
    allowed_calls: dict[str, set[str]] = field(default_factory=dict)
    concepts: dict[str, dict[str, Any]] = field(default_factory=dict)
    selection_tokens_by_path: dict[str, str] = field(default_factory=dict)
    successful_followup_calls: int = 0
    allow_empty_not_found: bool = False
    chroma_chars: int = 0
    chroma_budget_exhausted: bool = False
    use_navigation_refs: bool = False
    navigation_tools: set[str] = field(default_factory=set)
    navigation_refs: dict[str, tuple[str, str]] = field(default_factory=dict)
    refs_by_target: dict[tuple[str, str], str] = field(default_factory=dict)
    navigation_labels: dict[str, str] = field(default_factory=dict)
    rejected_navigation: list[dict[str, str]] = field(default_factory=list)
    rejected_rounds: int = 0
    retrieval_limited: bool = False
    limit_reason: str = ""

    def navigation_view(self, payload: Any) -> Any:
        """Expose host-issued references only for verified, offered targets."""
        if not self.use_navigation_refs or not isinstance(payload, dict):
            return payload
        if isinstance(payload.get("result"), dict) and "content" not in payload:
            return {**payload, "result": self.navigation_view(payload["result"])}
        result = dict(payload)
        for key in ("entries", "internal_links"):
            if not isinstance(payload.get(key), list):
                continue
            entries = []
            for item in payload[key]:
                if not isinstance(item, dict):
                    continue
                path, tool = item.get("path"), item.get("next_tool")
                entry = {k: v for k, v in item.items() if k != "ref"}
                if not isinstance(path, str) or not isinstance(tool, str):
                    entries.append(entry)
                    continue
                path = _normalize_knowledge_path(path)
                if (item.get("exists") is False
                        or tool not in self.navigation_tools
                        or tool not in self.allowed_calls.get(path, set())):
                    entry.pop("next_tool", None)
                    entry["available"] = False
                    entries.append(entry)
                    continue
                target = (tool, path)
                ref = self.refs_by_target.get(target)
                if ref is None:
                    ref = f"N{len(self.navigation_refs) + 1}"
                    self.refs_by_target[target] = ref
                    self.navigation_refs[ref] = target
                label = item.get("title") or item.get("label") or posixpath.basename(path) or "."
                self.navigation_labels[ref] = str(label)[:240]
                entry["ref"] = ref
                entry["title"] = self.navigation_labels[ref]
                entry["already_completed"] = _knowledge_call_key(tool, {"path": path}) in self.seen_calls
                entry.pop("path", None)
                entries.append(entry)
            result[key] = entries
        return result

    def resolve_navigation(self, tool: str, arguments: dict[str, Any]) -> dict[str, str] | None:
        ref = arguments.get("ref")
        if set(arguments) != {"ref"} or not isinstance(ref, str):
            return None
        target = self.navigation_refs.get(ref)
        if target is None or target[0] != tool:
            return None
        path = target[1]
        if tool not in self.navigation_tools or tool not in self.allowed_calls.get(path, set()):
            return None
        return {"path": path}

    def remaining_navigation(self, limit: int = 32) -> list[dict[str, str]]:
        result = []
        for ref, (tool, path) in reversed(tuple(self.navigation_refs.items())):
            if _knowledge_call_key(tool, {"path": path}) in self.seen_calls:
                continue
            result.append({"ref": ref, "title": self.navigation_labels[ref], "next_tool": f"okf__{tool}"})
            if len(result) >= limit:
                break
        return result

    def record_navigation_rejection(self, tool: Any, arguments: Any) -> None:
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = None
        ref = arguments.get("ref") if isinstance(arguments, dict) else None
        safe_ref = ref if isinstance(ref, str) and re.fullmatch(r"N[0-9]{1,9}", ref) else "(invalid or missing ref)"
        safe_tool = tool if tool in ("okf__knowledge_index", "okf__knowledge_read", "vector__knowledge_search") else "(unavailable tool)"
        self.rejected_navigation.append({"tool": safe_tool, "ref": safe_ref})
        self.rejected_navigation = self.rejected_navigation[-8:]

    def add_allowed_calls(self, calls: dict[str, set[str]]) -> None:
        for path, tool_names in calls.items():
            self.allowed_calls.setdefault(path, set()).update(tool_names)

    def register_concept(self, document: dict[str, Any]) -> str | None:
        if document.get("kind") != "concept":
            return None

        path = str(document["path"])
        selection_token = self.selection_tokens_by_path.get(path)
        if selection_token is None:
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            while True:
                suffix = "".join(secrets.choice(alphabet) for _ in range(6))
                selection_token = f"OKFSEL-{suffix}"
                if selection_token not in self.concepts:
                    break
            self.selection_tokens_by_path[path] = selection_token
        self.concepts[selection_token] = document
        return selection_token


def _validate_knowledge_selection(answer: str, state: _KnowledgeRunState) -> tuple[dict[str, Any] | None, str | None]:
    try:
        # A single complete JSON fence is harmless transport formatting.
        # Do not extract arbitrary objects from free-form prose.
        fenced = re.fullmatch(r"\s*```(?:json)?[ \t]*\r?\n(.*?)\r?\n```\s*", answer, flags=re.DOTALL | re.IGNORECASE)
        selection = json.loads(fenced.group(1) if fenced else answer)
    except json.JSONDecodeError:
        return None, "The final response is not a valid JSON object."
    if not isinstance(selection, dict):
        return None, "The final response is not a JSON object."
    found_content = selection.get("found_content")
    if not isinstance(found_content, bool):
        return selection, "`found_content` must be a boolean."
    selected_tokens = selection.get("selected_okf_tokens")
    if not isinstance(selected_tokens, list) or not all(isinstance(token, str) for token in selected_tokens):
        return selection, "`selected_okf_tokens` must be a list of strings."
    warnings = selection.get("warnings", [])
    if not isinstance(warnings, list) or not all(isinstance(warning, str) for warning in warnings):
        return selection, "`warnings` must be a list of strings."
    if found_content:
        if not selected_tokens:
            return selection, "A `selected_okf_tokens` selection is missing for `found_content: true`."
        unknown_tokens = sorted({token for token in selected_tokens if token not in state.concepts})
        if unknown_tokens:
            return selection, "These tokens do not belong to any successfully read concept: " + ", ".join(unknown_tokens)
    elif selected_tokens:
        return selection, "`selected_okf_tokens` must be empty for `found_content: false`."
    else:
        reason_code = selection.get("reason_code")
        if reason_code not in {"not_applicable", "not_found"}:
            return selection, "For `found_content: false`, `reason_code` must be `not_applicable` or `not_found`."
        if reason_code == "not_applicable" and state.successful_followup_calls > 0:
            return selection, "`not_applicable` is only allowed before repository research begins."
        if reason_code == "not_found" and not state.concepts and not state.allow_empty_not_found:
            return selection, "`not_found` is only allowed after at least one concept document was read and evaluated."
    return selection, None


def _fallback_knowledge_selection(selection: dict[str, Any] | None, state: _KnowledgeRunState, *, reason: str) -> dict[str, Any]:
    selected_tokens: list[str] = []
    if selection is not None:
        raw_tokens = selection.get("selected_okf_tokens")
        if isinstance(raw_tokens, list):
            selected_tokens = list(dict.fromkeys(token for token in raw_tokens if isinstance(token, str) and token in state.concepts))
    strategy = "valid_tokens_from_invalid_response"
    if not selected_tokens:
        selected_tokens = list(state.concepts)
        strategy = "all_read_concepts" if selected_tokens else "no_read_concepts"
    warnings: list[str] = []
    if selection is not None:
        raw_warnings = selection.get("warnings")
        if isinstance(raw_warnings, list):
            warnings = list(dict.fromkeys(warning for warning in raw_warnings if isinstance(warning, str)))
    fallback = {"strategy": strategy, "reason": reason}
    if selected_tokens:
        return {"found_content": True, "selected_okf_tokens": selected_tokens, "warnings": warnings, "agent_fallback": fallback}
    return {"found_content": False, "selected_okf_tokens": [], "warnings": warnings, "reason_code": "retrieval_incomplete", "reason": "The Knowledge run could not produce a supported concept selection.", "agent_fallback": fallback}


def _assemble_knowledge_payload(selection: dict[str, Any], concepts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    selected_tokens = selection.get("selected_okf_tokens")
    if not isinstance(selected_tokens, list) or not selected_tokens:
        raise RuntimeError("The OKF Knowledge run returned no selected OKF tokens.")
    unique_tokens: list[str] = []
    seen_tokens: set[str] = set()
    for token in selected_tokens:
        if not isinstance(token, str):
            raise RuntimeError("The OKF Knowledge run returned an invalid OKF token.")
        if token not in seen_tokens:
            unique_tokens.append(token)
            seen_tokens.add(token)
    unknown_tokens = [token for token in unique_tokens if token not in concepts]
    if unknown_tokens:
        raise RuntimeError("The OKF Knowledge run selected unknown OKF tokens: " + ", ".join(unknown_tokens))
    raw_warnings = selection.get("warnings", [])
    if not isinstance(raw_warnings, list) or not all(isinstance(warning, str) for warning in raw_warnings):
        raise RuntimeError("The OKF Knowledge run returned invalid warnings.")
    warnings = list(dict.fromkeys(raw_warnings))
    content: list[dict[str, str]] = []
    for token in unique_tokens:
        document = concepts[token]
        path = str(document["path"])
        content.append({"concept": path, "content_type": "full", "content": document["content"]})
        warning = document.get("warning")
        if isinstance(warning, str) and warning:
            formatted_warning = f"{path}: {warning}"
            if formatted_warning not in warnings:
                warnings.append(formatted_warning)
    payload = {"found_content": True, "content": content, "warnings": warnings}
    if selection.get("retrieval_incomplete") is True:
        payload["retrieval_incomplete"] = True
    return payload


# Hard upper bounds for cumulative Chroma references in one Knowledge run.
MAX_CHROMA_SELECTED_CHUNKS = 40
MAX_CHROMA_SELECTED_CHARS = 128_000


def _register_chroma_results(
    state: _KnowledgeRunState,
    result: dict[str, Any],
) -> dict[str, Any]:
    """Register only bounded, host-issued Chroma hits across *all* searches.

    Duplicate IDs keep their original text from the first verified result.
    Never return a selection token for a hit not registered in state.
    """
    entries = result.get("entries")
    if not isinstance(entries, list):
        raise ValueError("Chroma search did not return a valid match list.")
    enriched: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Chroma match has an invalid format.")
        record_id, content = entry.get("id"), entry.get("content")
        if not isinstance(record_id, str) or not record_id or not isinstance(content, str) or not content.strip():
            raise ValueError("Chroma match has no valid ID or content.")
        path = f"chroma:{record_id}"
        known_token = state.selection_tokens_by_path.get(path)
        if known_token is not None:
            # Keep the first snapshot stable throughout the Knowledge run.
            known = state.concepts[known_token]
            enriched.append({
                "id": known["record_id"], "source": known["source"],
                "content": known["content"], "metadata": known["metadata"],
                "distance": known["distance"], "selection_token": known_token,
            })
            continue
        if (
            len(state.concepts) >= MAX_CHROMA_SELECTED_CHUNKS
            or state.chroma_chars + len(content) > MAX_CHROMA_SELECTED_CHARS
        ):
            state.chroma_budget_exhausted = True
            break
        document = {
            "kind": "concept", "path": path, "record_id": record_id,
            "content": content, "source": entry.get("source"),
            "metadata": entry.get("metadata"),
            "distance": entry.get("distance"),
        }
        token = state.register_concept(document)
        if token is None:
            raise RuntimeError("Chroma-Treffer konnte nicht registriert werden.")
        state.chroma_chars += len(content)
        enriched.append({**entry, "selection_token": token})
    return {
        "query": result.get("query"), "entries": enriched,
        "budget_exhausted": state.chroma_budget_exhausted,
    }


def _assemble_chroma_payload(
    selection: dict[str, Any],
    state: _KnowledgeRunState,
) -> dict[str, Any]:
    """Return only selected, host-verified Chroma records as untrusted context."""
    tokens = selection.get("selected_okf_tokens")
    if not isinstance(tokens, list) or not tokens:
        raise ValueError("No Chroma matches were selected.")
    records: list[dict[str, Any]] = []
    for token in dict.fromkeys(tokens):
        document = state.concepts.get(token)
        if document is None:
            raise ValueError("Unbekannter Chroma-Auswahltoken.")
        records.append({
            "id": document["record_id"],
            "source": document["source"],
            "metadata": document["metadata"],
            "distance": document["distance"],
            "content": document["content"],
        })
    warnings = selection.get("warnings", [])
    if not isinstance(warnings, list) or not all(isinstance(x, str) for x in warnings):
        raise ValueError("Invalid warnings in Chroma selection.")
    return {"found_content": True, "backend": "chroma", "content": records, "warnings": list(dict.fromkeys(warnings))}
