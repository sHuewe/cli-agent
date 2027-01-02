"""Bounded evidence compaction settings shared by product and native sessions."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EvidenceCompactionConfig:
    immediate_threshold_bytes: int = 5 * 1024
    visible_result_budget_bytes: int = 32 * 1024
    keep_recent_tool_results: int = 3

    def __post_init__(self):
        for name in ("immediate_threshold_bytes", "visible_result_budget_bytes", "keep_recent_tool_results"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"agent.evidence_compaction.{name} must be a nonnegative integer.")


def parse_evidence_compaction(value: Any) -> EvidenceCompactionConfig:
    if isinstance(value, EvidenceCompactionConfig):
        return value
    if not isinstance(value, dict) or set(value) - set(EvidenceCompactionConfig.__dataclass_fields__):
        raise ValueError("[agent.evidence_compaction] must be a table containing only compaction settings.")
    return EvidenceCompactionConfig(**value)
