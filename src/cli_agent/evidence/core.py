"""Plan-independent, bounded evidence store and source registry.

Shared by the native capability and the product adapter. No runtime, plan,
model, workspace or session-persistence dependency.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any

from cli_agent.evidence.compaction import EvidenceCompactionConfig, parse_evidence_compaction
from cli_agent.evidence.source_aliases import ContextSourceAliases
from cli_agent.evidence.lineage import LINEAGE_FIELDS, expand_lineage, lineage_metadata

MAX_SOURCE_CALLS = 1000
MAX_SOURCE_RECALL_CHARS = 8192
MAX_SOURCE_CATALOG_BYTES = 16 * 1024
MAX_RECALL_CALLS = 2048
USER_EVIDENCE_STATUS = "user_provided"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}\Z")


class EvidenceInputError(ValueError):
    pass


class EvidenceValidationRejected(EvidenceInputError):
    """A completed validator call rejected the proposed finding on its merits."""

    def __init__(self, status: str, reason: str) -> None:
        self.status = status
        self.reason = reason
        super().__init__(f"{status}: {reason}")

def visible_evidence_state(entries: dict) -> dict:
    """Model-facing findings without raw provenance."""
    visible = [
        {
            "id": item["id"],
            "type": item["type"],
            "statement": item["statement"],
            "source_refs": [
                source["source_ref"] for source in item["tool_calls"]
                if "source_ref" in source
            ],
        }
        for item in entries.values()
    ]
    return {"evidences": visible}


class EvidenceStore:
    def __init__(self, *, compaction: EvidenceCompactionConfig = EvidenceCompactionConfig()) -> None:
        self.compaction = parse_evidence_compaction(compaction)
        self.evidences: dict[str, dict[str, Any]] = {}
        self.tool_results: dict[str, dict[str, Any]] = {}
        # Source payloads are kept separately from compact evidence provenance.
        # Context entries share the reference registry, never the compaction set.
        self.source_payloads: dict[str, str] = {}
        self.active_context_refs: set[str] = set()
        self.current_user_source_ref: str | None = None
        self.evidence_source_refs: dict[str, str] = {}
        self.context_source_aliases = ContextSourceAliases()
        self._next_source_number = 1
        self.compacted: set[str] = set()
        self._source_recall_enabled = True
        self._recall_excluded_calls: set[str] = set()
        self._source_recall_calls: dict[str, set[str]] = {}
        # Task-local latest semantic rejection per evidence ID; never a source.
        self.rejected_evidence_calls: dict[str, str] = {}


    def register_result(self, call_id: str | None, *, tool_name: str,
                        content: str | None = None, parent_source_refs: list[str] | None = None,
                        operation_parameters: dict[str, Any] | None = None,
                        lineage_complete: bool = True, metadata_only: bool = False) -> str | None:
        """Register an authorized source and optional host-verified relationships atomically."""
        metadata = {"metadata_only": True} if metadata_only is True else {}
        if parent_source_refs is not None or operation_parameters is not None or not lineage_complete:
            metadata.update(parent_source_refs=parent_source_refs if parent_source_refs is not None else [],
                            operation_parameters=operation_parameters if operation_parameters is not None else {},
                            lineage_complete=lineage_complete)
        return self._register_result(call_id, tool_name=tool_name, content=content, metadata=metadata)

    def lineage_sources(self, sources, *, strict=False, max_sources=None):
        try:
            return expand_lineage(sources, self.tool_results, strict=strict, max_sources=max_sources)
        except ValueError as exc:
            raise EvidenceInputError(f"insufficient_sources: {exc}") from exc

    def cited_source_calls(self, entries=None) -> set[str]:
        entries = self.evidences if entries is None else entries
        return {source["call_id"] for source in self.lineage_sources(
            [source for record in entries.values() for source in record["tool_calls"]])}

    def get_source_snapshot(self, ref: str) -> dict[str, Any]:
        """Return the immutable, stored textual snapshot of a source by reference.

        A known reference without a retained payload returns content=None.
        Never re-read a file, invoke a tool, or resolve a newer evidence revision.
        The host is responsible for scope selection and authorization.
        """
        if not isinstance(ref, str) or not ref:
            raise KeyError(ref)
        matches = [(key, source) for key, source in self.tool_results.items()
                   if source.get("source_ref") == ref]
        if len(matches) != 1:
            raise KeyError(ref)
        key, source = matches[0]
        return {"ref": ref, "kind": source.get("source_kind", "tool"),
                "type": source.get("tool_name", ""), "label": source.get("label", ""),
                "content": self.source_payloads.get(key),
                **({"metadata_only": True} if source.get("metadata_only") is True else {}),
                **{field: copy.deepcopy(source[field]) for field in LINEAGE_FIELDS if field in source}}

    @property
    def source_limit(self) -> int:
        return MAX_SOURCE_CALLS

    def _register_result(
        self,
        call_id: str | None,
        *,
        tool_name: str,
        metadata: dict[str, Any] | None = None,
        content: str | None = None,
    ) -> str | None:
        if not isinstance(call_id, str) or not call_id or len(call_id) > 128:
            return
        if call_id in self.tool_results:
            return self.tool_results[call_id]["source_ref"]
        metadata = metadata or {}
        try:
            lineage = lineage_metadata(metadata, {s["source_ref"] for s in self.tool_results.values()}
                                       if any(key in metadata for key in LINEAGE_FIELDS) else set())
        except ValueError as exc:
            raise EvidenceInputError(str(exc)) from exc
        if len(self.tool_results) >= self.source_limit:
            cited = self.cited_source_calls()
            parents = set(lineage.get("parent_source_refs", []))
            cited.update(source["call_id"] for source in self.lineage_sources([
                {**source, "call_id": key} for key, source in self.tool_results.items()
                if source.get("source_ref") in parents]))
            victim = next((key for key, meta in self.tool_results.items()
                           if key not in cited and key not in self.compacted
                           and meta.get("source_ref") not in self.active_context_refs), None)
            if victim is None:
                return None
            del self.tool_results[victim]
            self.source_payloads.pop(victim, None)
        source_ref = f"S{self._next_source_number}"
        self._next_source_number += 1
        source: dict[str, Any] = {"tool_name": tool_name, "source_ref": source_ref}
        source.update({k: v for k, v in (metadata or {}).items()
                       if k not in {"source_ref", "tool_name", "source_kind", "label", *LINEAGE_FIELDS}})
        source.update(lineage)
        self.tool_results[call_id] = source
        self._remember_source_payload(call_id, content)
        return source_ref


    def _remember_source_payload(self, call_id: str, content: str | None) -> None:
        # Never silently truncate a validation source. Older/oversized sources
        # without an available snapshot are explicitly insufficient for validation.
        if not isinstance(content, str) or call_id in self.source_payloads:
            return
        limit = 16 * 1024 * 1024
        size = len(content.encode("utf-8"))
        if size > limit:
            return
        used = sum(len(value.encode("utf-8")) for value in self.source_payloads.values())
        if used + size <= limit:
            self.source_payloads[call_id] = content


    def register_context(self, kind: str, label: str, value: Any) -> str | None:
        """Register an immutable reference snapshot without making it compactable."""
        content = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
        identity = hashlib.sha256(
            json.dumps([kind, label, content], ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        prefix = "E" if kind == "evidence" else "C"
        call_id = "context:" + identity
        ref = self.context_source_aliases.allocate(call_id, prefix)
        if ref is None:
            return None
        if call_id not in self.tool_results:
            if len(self.tool_results) >= self.source_limit:
                cited = self.cited_source_calls()
                victim = next((key for key, source in self.tool_results.items()
                               if key not in cited and key not in self.compacted
                               and source.get("source_ref") not in self.active_context_refs), None)
                if victim is None:
                    return None
                del self.tool_results[victim]
                self.source_payloads.pop(victim, None)
            self.tool_results[call_id] = {
                "source_ref": ref, "tool_name": kind,
                "source_kind": "evidence" if kind == "evidence" else "context",
                "label": label,
            }
        self._remember_source_payload(call_id, content)
        self.active_context_refs.add(ref)
        return ref


    def sync_evidence_sources(self) -> None:
        """Expose current immutable evidence versions as optional derived sources."""
        self.active_context_refs.difference_update(self.evidence_source_refs.values())
        self.evidence_source_refs = {}
        for evidence_id, record in self.evidences.items():
            ref = self.register_context("evidence", evidence_id, {
                "evidence_id": evidence_id, "type": record["type"],
                "statement": record["statement"],
                "validation_status": record.get("validation_status", "not_validated"),
                "source_refs": [source.get("source_ref", source["call_id"])
                                for source in record["tool_calls"]],
            })
            if ref:
                self.evidence_source_refs[evidence_id] = ref


    def note_evidence_validation_result(self, evidence_id: str, rejected_call_id: str | None) -> None:
        """Mark superseded rejection returns for compaction; keep diagnostics intact."""
        previous = self.rejected_evidence_calls.pop(evidence_id, None)
        if previous is not None:
            self.compacted.add(previous)
        if rejected_call_id is not None:
            self.rejected_evidence_calls[evidence_id] = rejected_call_id


    def _source_recallable(self, call_id: str) -> bool:
        source = self.tool_results.get(call_id)
        return bool(source is not None and source.get("source_kind", "tool") == "tool"
                    and call_id in self.source_payloads and call_id not in self._recall_excluded_calls)

    def set_source_recall_enabled(self, enabled: bool) -> None:
        self._source_recall_enabled = enabled
        if not enabled:
            # Do not keep original tool results hidden when a host's current
            # tool policy disables recall (e.g. a restricted Flow step).
            self.compacted.difference_update(self.tool_results)

    def _source_catalog_entry(self, call_id: str) -> dict:
        source = self.tool_results[call_id]
        return {"tool_name": source["tool_name"][:96], "total_chars": len(self.source_payloads[call_id]),
                **({"parent_source_refs": list(source["parent_source_refs"])}
                   if source.get("parent_source_refs") else {})}

    def compacted_source_catalog(self) -> dict[str, dict]:
        return {source["source_ref"]: self._source_catalog_entry(call_id)
                for call_id, source in self.tool_results.items()
                if call_id in self.compacted and self._source_recallable(call_id)}

    def current_evidence_refs_by_call(self) -> dict[str, list[str]]:
        """Current finding versions citing each source, directly or through lineage."""
        refs: dict[str, list[str]] = {}
        for evidence_id, record in self.evidences.items():
            ref = self.evidence_source_refs.get(evidence_id)
            if ref is None:
                continue
            for source in self.lineage_sources(record["tool_calls"]):
                refs.setdefault(source["call_id"], []).append(ref)
        return refs

    def compacted_result_placeholders(self, evidence_refs=None) -> dict[str, dict[str, Any]]:
        """Describe recoverable source returns and recalls without changing history."""
        if not self._source_recall_enabled:
            return {}
        catalog = self.compacted_source_catalog()
        by_call = {call_id: source["source_ref"] for call_id, source in self.tool_results.items()
                   if source["source_ref"] in catalog}
        if not by_call:
            return {}
        if evidence_refs is None:
            evidence_refs = self.current_evidence_refs_by_call()
        placeholders = {}
        for call_id, source_ref in by_call.items():
            placeholder = self._source_placeholder(source_ref, evidence_refs.get(call_id, []))
            placeholders[call_id] = placeholder
            for recall_id in self._source_recall_calls.get(call_id, set()) & self.compacted:
                placeholders[recall_id] = placeholder
        return placeholders

    @staticmethod
    def _source_placeholder(ref: str, evidence_refs: list[str]) -> dict:
        return {"source_ref": ref, "status": "success", "compacted": True,
                "evidence_refs": evidence_refs, "retrievable": True}

    def recall_source(self, ref: str, offset: int = 0, *, recall_call_id: str | None = None) -> dict:
        """Read a page of a hidden textual tool result, never re-run a tool."""
        matches = [key for key, source in self.tool_results.items() if source.get("source_ref") == ref]
        if (not self._source_recall_enabled or len(matches) != 1
                or matches[0] not in self.compacted or not self._source_recallable(matches[0])):
            raise EvidenceInputError("Compacted source is unavailable. Use an offered compacted source reference.")
        call_id = matches[0]
        content = self.source_payloads[call_id]
        if type(offset) is not int or not 0 <= offset <= len(content):
            raise EvidenceInputError("Invalid source offset.")
        end = min(offset + MAX_SOURCE_RECALL_CHARS, len(content))
        if recall_call_id and sum(map(len, self._source_recall_calls.values())) < MAX_RECALL_CALLS:
            self._source_recall_calls.setdefault(call_id, set()).add(recall_call_id)
        return {"status": "success", "source_ref": ref, "tool_name": self.tool_results[call_id]["tool_name"],
                "content": content[offset:end], "offset": offset, "total_chars": len(content),
                "next_offset": end if end < len(content) else None,
                **({"metadata_only": True} if self.tool_results[call_id].get("metadata_only") is True else {})}

    def compact_sources(self, sources: list[dict]) -> None:
        """Compact only recoverable tool results in the trusted source chain."""
        if not self._source_recall_enabled:
            return
        catalog = self.compacted_source_catalog()
        for source in self.lineage_sources(sources):
            call_id = source["call_id"]
            if not self._source_recallable(call_id):
                continue
            visible_bytes = self.tool_results[call_id].get("visible_result_bytes")
            if type(visible_bytes) is not int or visible_bytes < 0:
                visible_bytes = len(self.source_payloads[call_id].encode("utf-8"))
            if visible_bytes <= self.compaction.immediate_threshold_bytes:
                continue
            if call_id not in self.compacted:
                ref = source["source_ref"]
                candidate = {**catalog, ref: self._source_catalog_entry(call_id)}
                if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) > MAX_SOURCE_CATALOG_BYTES:
                    # Do not hide a source we cannot advertise for recall.
                    continue
                catalog = candidate
                self.compacted.add(call_id)
            # If a source was recalled for another finding, compact the recall
            # response with the original. It never acquires a new S reference.
            self.compacted.update(self._source_recall_calls.get(call_id, ()))

    def compact_to_budget(self, returns: list[tuple[str, str, int]], *, other_visible_bytes: int = 0) -> bool:
        """Compact recoverable old source returns until the soft byte budget is met.

        Each tuple is (visible return key, original source call key, projected
        UTF-8 bytes), in actual history order. Only visible registered tool
        sources and tracked recalls are candidates; other visible tool returns
        count toward the budget but cannot be hidden. Canonical messages stay intact.
        """
        budget = self.compaction.visible_result_budget_bytes
        if not budget or not self._source_recall_enabled or not returns:
            return False

        def size(value):
            return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))

        catalog = self.compacted_source_catalog()
        total = (other_visible_bytes + sum(byte_count for _, _, byte_count in returns)
                 + (size(catalog) if catalog else 0))
        if total <= budget:
            return False

        # A recently recalled source is active too. Do not hide its new page
        # merely because the original call occurred long ago.
        keep = self.compaction.keep_recent_tool_results
        recent = {key for _, key, _ in returns[-keep:]} if keep else set()
        groups: dict[str, list[tuple[str, int]]] = {}
        for return_key, source_key, byte_count in returns:
            if return_key not in self.compacted:
                groups.setdefault(source_key, []).append((return_key, byte_count))

        def successful(key):
            source = self.tool_results.get(key)
            return bool(source and source.get("source_kind", "tool") == "tool"
                        and source.get("sandbox_exit_code", 0) == 0)

        # A known parent of a visible, successful result is a good candidate
        # even without findings. Do not infer missing/incomplete lineage.
        by_ref = {source["source_ref"]: key for key, source in self.tool_results.items()}
        ancestors: set[str] = set()
        pending = [parent for key in groups if successful(key)
                   and self.tool_results[key].get("lineage_complete") is True
                   for parent in self.tool_results[key].get("parent_source_refs", [])]
        for ref in pending:
            key = by_ref.get(ref)
            if key is None or key in ancestors or not successful(key):
                continue
            ancestors.add(key)
            source = self.tool_results[key]
            if source.get("lineage_complete") is True:
                pending.extend(source.get("parent_source_refs", []))

        cited = self.cited_source_calls()
        evidence_refs = self.current_evidence_refs_by_call()
        # Stable ordering: upstream sources first, then oldest cited sources.
        candidates = sorted((key for key in groups if key not in recent and successful(key)
                             and self._source_recallable(key) and (key in ancestors or key in cited)),
                            key=lambda key: key not in ancestors)
        changed = False
        for key in candidates:
            if total <= budget:
                break
            ref = self.tool_results[key]["source_ref"]
            new_catalog = catalog if ref in catalog else {**catalog, ref: self._source_catalog_entry(key)}
            new_catalog_size = size(new_catalog)
            if new_catalog_size > MAX_SOURCE_CATALOG_BYTES:
                continue
            added_catalog_bytes = new_catalog_size - (size(catalog) if catalog else 0)
            placeholder_bytes = size(self._source_placeholder(ref, evidence_refs.get(key, [])))
            saved = sum(byte_count - placeholder_bytes for _, byte_count in groups[key]) - added_catalog_bytes
            if saved <= 0:
                continue  # Never increase context by compacting a tiny result.
            self.compacted.add(key)
            self.compacted.update(self._source_recall_calls.get(key, ()))
            catalog = new_catalog
            total -= saved
            changed = True
        return changed

    def begin_task(self) -> None:
        """Retain session findings, reset task-local visibility."""
        self.compacted.clear()
        self._source_recall_calls.clear()
        self.rejected_evidence_calls.clear()
        self.active_context_refs.clear()
        self.current_user_source_ref = None
        self.evidence_source_refs.clear()
        # Keep cited historical snapshots for revisions; discard inactive,
        # uncited context snapshots. User-supplied context itself is untouched.
        cited = self.cited_source_calls()
        for call_id, source in list(self.tool_results.items()):
            if source.get("source_kind", "tool") != "tool" and call_id not in cited:
                self.tool_results.pop(call_id)
                self.source_payloads.pop(call_id, None)

    def _resolve_refs(self, value: Any) -> list[dict]:
        if (not isinstance(value, list) or not 1 <= len(value) <= 16
                or any(not isinstance(ref, str) for ref in value)
                or len(value) != len(set(value))):
            raise EvidenceInputError("source_refs requires 1–16 distinct sources.")
        sources = {s["source_ref"]: (call_id, s)
                   for call_id, s in self.tool_results.items()
                   if "source_ref" in s and (
                       s.get("source_kind", "tool") == "tool"
                       or s["source_ref"] in self.active_context_refs)}
        result = []
        for ref in value:
            if not isinstance(ref, str) or ref not in sources:
                raise EvidenceInputError(f"Unbekannte source_ref: {ref!r}. Use an offered S/C/E source reference.")
            call_id, source = sources[ref]
            result.append({"call_id": call_id,
                           "description": source["tool_name"], **copy.deepcopy(source)})
        return result


    def _validated_record(self, args: dict) -> dict:
        required = {"id", "statement", "source_refs"}
        if not isinstance(args, dict) or not required <= set(args) or set(args) - (required | {"type"}):
            raise EvidenceInputError("add_evidence requires id, statement, source_refs; type defaults to hypothesis.")
        evidence_type = args.get("type", "hypothesis")
        evidence_id = args["id"]
        if not isinstance(evidence_id, str) or not _ID.fullmatch(evidence_id):
            raise EvidenceInputError("Invalid evidence ID.")
        if evidence_type not in ("observation", "calculation", "hypothesis"):
            raise EvidenceInputError("Invalid evidence type.")
        statement = args["statement"]
        if not isinstance(statement, str) or not statement.strip() or len(statement) > 1200:
            raise EvidenceInputError("Evidence-Statement fehlt oder ist zu lang.")
        sources = self._resolve_refs(args["source_refs"])
        if any(source.get("source_kind") == "evidence" and source.get("label") == evidence_id
               for source in sources):
            raise EvidenceInputError("An evidence cannot support itself.")
        return {
            "id": evidence_id, "type": evidence_type, "statement": statement,
            "tool_calls": sources,
        }


    def _check_budget(self, entries: dict) -> None:
        if len(entries) > 64:
            raise EvidenceInputError("Evidence limit exceeded.")
        state = visible_evidence_state(entries)
        if len(json.dumps(state, ensure_ascii=False).encode("utf-8")) > 32000:
            raise EvidenceInputError("Evidence state exceeds the size limit.")


    def add_evidence(self, args: dict) -> None:
        record = self._validated_record(args)
        if record["id"] in self.evidences:
            raise EvidenceInputError("Evidence-ID existiert bereits. Nutze update_evidence.")
        candidate = {**self.evidences, record["id"]: record}
        self._check_budget(candidate)
        self.evidences = candidate
        self.compact_sources(record["tool_calls"])


    def remove_evidence(self, args: dict) -> dict:
        if not isinstance(args, dict) or set(args) != {"evidence_ids"}:
            raise EvidenceInputError("remove_evidence accepts only evidence_ids.")
        ids = args["evidence_ids"]
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 64
                or any(not isinstance(i, str) for i in ids)
                or len(set(ids)) != len(ids)):
            raise EvidenceInputError("Invalid evidence IDs.")
        unknown = [i for i in ids if i not in self.evidences]
        if unknown:
            raise EvidenceInputError("Unbekannte Evidence-IDs: " + ", ".join(unknown))
        candidate = {k: v for k, v in self.evidences.items() if k not in set(ids)}
        self._check_budget(candidate)
        self.evidences = candidate
        return {"removed": ids, "remaining": len(candidate)}


    def _update_fields(self) -> set[str]:
        return {"id", "type", "statement", "source_refs", "remove"}

    def _patch_record(self, record: dict, args: dict) -> None:
        """Optional product-only record extension."""

    def merge_key(self, record: dict) -> tuple:
        return (record["type"],)

    def update_evidence(self, args: dict) -> None:
        fields = self._update_fields()
        if (not isinstance(args, dict) or "id" not in args or set(args) - fields
                or len(args) == 1):
            raise EvidenceInputError("update_evidence requires id and at least one changed field.")
        key = args["id"]
        if not isinstance(key, str) or key not in self.evidences:
            raise EvidenceInputError("Evidence-ID nicht gefunden.")
        if args.get("remove") is True:
            if set(args) != {"id", "remove"}:
                raise EvidenceInputError("remove=true erlaubt nur id und remove.")
            self.evidences = {k: v for k, v in self.evidences.items() if k != key}
            return
        if "remove" in args:
            raise EvidenceInputError("remove darf nur true sein.")
        record = copy.deepcopy(self.evidences[key])
        for field in ("statement", "type"):
            if field in args:
                record[field] = args[field]
        if (not isinstance(record["statement"], str) or not record["statement"].strip()
                or len(record["statement"]) > 1200
                or record["type"] not in ("observation", "calculation", "hypothesis")):
            raise EvidenceInputError("Invalid evidence statement or type.")
        self._patch_record(record, args)
        if "source_refs" in args:
            record["tool_calls"] = self._resolve_refs(args["source_refs"])
        if any(source.get("source_kind") == "evidence" and source.get("label") == key
               for source in record["tool_calls"]):
            raise EvidenceInputError("An evidence cannot support itself.")
        if record == self.evidences[key]:
            raise EvidenceInputError("Evidence update contains no changes.")
        if any(record.get(field) != self.evidences[key].get(field)
               for field in ("statement", "type", "tool_calls")):
            record.pop("validation_status", None)
        candidate = {**self.evidences, key: record}
        self._check_budget(candidate)
        self.evidences = candidate
        self.compact_sources(record["tool_calls"])


    def _set_user_evidence(self, args: dict, *, create: bool) -> None:
        """Trusted host operation, not a model tool. No inference or validator.

        The caller must own exclusive write access to the session. User findings
        can cite registered snapshots (including historical context) or, without
        other sources, the user's own immutable statement.
        """
        if not isinstance(args, dict) or set(args) != {"id", "type", "statement", "source_refs"}:
            raise EvidenceInputError("Expected id, type, statement and source_refs.")
        key = args["id"]
        if not isinstance(key, str) or not _ID.fullmatch(key):
            raise EvidenceInputError("Invalid evidence ID.")
        if create == (key in self.evidences):
            raise EvidenceInputError("Evidence ID already exists." if create else "Evidence ID not found.")
        statement = args["statement"]
        if (not isinstance(statement, str) or not statement.strip() or len(statement) > 1200
                or "\x00" in statement or args["type"] not in ("observation", "calculation", "hypothesis")):
            raise EvidenceInputError("Invalid evidence statement or type.")
        try:
            statement.encode("utf-8")
        except UnicodeError as exc:
            raise EvidenceInputError("Statement must be valid UTF-8.") from exc
        refs = args["source_refs"]
        if (not isinstance(refs, list) or len(refs) > 16
                or any(not isinstance(ref, str) for ref in refs) or len(set(refs)) != len(refs)):
            raise EvidenceInputError("Expected up to 16 distinct source references.")

        # Stage source registration and the record together; an invalid edit
        # must not consume aliases, evict snapshots or change compaction state.
        preview = copy.copy(self)
        preview.tool_results = dict(self.tool_results)
        preview.source_payloads = dict(self.source_payloads)
        preview.active_context_refs = set(self.active_context_refs)
        preview.context_source_aliases = copy.deepcopy(self.context_source_aliases)
        if not refs:
            ref = preview.register_context("user_evidence", key, {"statement": statement, "type": args["type"]})
            if ref is None or not any(meta.get("source_ref") == ref and call_id in preview.source_payloads
                                      for call_id, meta in preview.tool_results.items()):
                raise EvidenceInputError("User source exceeds the registry budget.")
            refs = [ref]
        # Historical context can be selected by the user, but must not be made
        # globally available to the model merely because it was selected here.
        active = set(preview.active_context_refs)
        preview.active_context_refs.update(refs)
        record = preview._validated_record({**args, "source_refs": refs})
        preview.active_context_refs = active
        record["validation_status"] = USER_EVIDENCE_STATUS
        candidate = {**preview.evidences, key: record}
        preview._check_budget(candidate)
        self.evidences = candidate
        self.tool_results = preview.tool_results
        self.source_payloads = preview.source_payloads
        self.active_context_refs = preview.active_context_refs
        self.context_source_aliases = preview.context_source_aliases
        old_ref = self.evidence_source_refs.pop(key, None)
        if old_ref is not None:
            self.active_context_refs.discard(old_ref)
        # Do not compact tool results solely because a human selected them.

    def model_snapshot(self) -> dict[str, Any]:
        """Only task-relevant working memory; omit internal compaction IDs."""
        result = visible_evidence_state(self.evidences)
        catalog = self.compacted_source_catalog()
        if catalog:
            result["compacted_sources"] = catalog
        if self.evidence_source_refs:
            result["evidence_source_refs"] = {
                key: ref for key, ref in self.evidence_source_refs.items()
                if key in self.evidences
            }
        return result
