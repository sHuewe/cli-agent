"""Session-wide short aliases for immutable context/evidence source identities.

Keep this allocator separate from the bounded source-payload registry:
eviction must never cause a visible alias to identify a different snapshot.
Sub-runs share the allocator but not each other's source visibility.
"""
from __future__ import annotations

import re
from typing import Any

MAX_CONTEXT_SOURCE_ALIASES = 16_384
_IDENTITY = re.compile(r"context:[0-9a-f]{64}\Z")
_ALIAS = re.compile(r"([CE])([1-9][0-9]{0,4})\Z")
_LEGACY_ALIAS = re.compile(r"[CE][0-9a-f]{16}\Z")


class ContextSourceAliases:
    def __init__(self) -> None:
        self.refs: dict[str, str] = {}
        self._next = {"C": 1, "E": 1}

    def allocate(self, identity: str, prefix: str) -> str | None:
        existing = self.refs.get(identity)
        if existing is not None:
            if not existing.startswith(prefix):
                raise ValueError("Source identity prefix mismatch.")
            return existing
        if len(self.refs) >= MAX_CONTEXT_SOURCE_ALIASES:
            return None
        ref = f"{prefix}{self._next[prefix]}"
        self._next[prefix] += 1
        self.refs[identity] = ref
        return ref

    def restore(self, aliases: Any, tool_results: dict, evidences: dict) -> None:
        """Load the allocator and migrate snapshots from the hash-ref prototype.

        Only provenance metadata is rewritten during legacy migration. Raw
        source snapshots are immutable and may contain historical references.
        Ordinary tool references (S...) are not modified.
        """
        legacy = aliases is None
        if not legacy:
            if not isinstance(aliases, dict) or len(aliases) > MAX_CONTEXT_SOURCE_ALIASES:
                raise ValueError("Invalid saved context aliases.")
            used: set[str] = set()
            for identity, ref in aliases.items():
                match = _ALIAS.fullmatch(ref) if isinstance(ref, str) else None
                if (not isinstance(identity, str) or not _IDENTITY.fullmatch(identity)
                        or match is None or ref in used
                        or int(match[2]) > MAX_CONTEXT_SOURCE_ALIASES):
                    raise ValueError("Invalid saved context alias.")
                used.add(ref)
                self.refs[identity] = ref
                self._next[match[1]] = max(self._next[match[1]], int(match[2]) + 1)

        def restore_source(identity: str, source: dict) -> None:
            kind = source.get("source_kind")
            if kind not in {"context", "evidence"}:
                return
            prefix = "C" if kind == "context" else "E"
            if not isinstance(identity, str) or not _IDENTITY.fullmatch(identity):
                raise ValueError("Invalid saved context source identity.")
            ref = source.get("source_ref")
            if legacy:
                if (not isinstance(ref, str) or not _LEGACY_ALIAS.fullmatch(ref)
                        or ref != prefix + identity.split(":", 1)[1][:16]):
                    raise ValueError("Invalid legacy context alias.")
                new_ref = self.allocate(identity, prefix)
                if new_ref is None:
                    raise ValueError("Too many legacy context aliases.")
                source["source_ref"] = new_ref
            elif (not isinstance(ref, str) or not ref.startswith(prefix)
                  or self.refs.get(identity) != ref):
                raise ValueError("Saved context alias does not match source.")

        for identity, source in tool_results.items():
            restore_source(identity, source)
        for record in evidences.values():
            sources = record.get("tool_calls", [])
            if not isinstance(sources, list):
                raise ValueError("Invalid saved evidence sources.")
            for source in sources:
                if not isinstance(source, dict):
                    raise ValueError("Invalid saved evidence source.")
                restore_source(source.get("call_id"), source)
