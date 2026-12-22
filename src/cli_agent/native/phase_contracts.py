"""Public phase I/O contracts; no raw cli-agent session is exported.

The host still owns authorization, provenance, message history and persistence.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, revalidate_instances='always')


class PlanStep(_Contract):
    id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$')
    description: str = Field(min_length=1, max_length=320)
    status: Literal['pending']


class Plan(_Contract):
    goal: str = Field(min_length=1, max_length=300)
    steps: list[PlanStep] = Field(min_length=1, max_length=16)

    @model_validator(mode='after')
    def check_plan(self):
        from cli_agent.state.evidence_state import EvidenceState
        EvidenceState._validate_plan(self.model_dump())
        return self


class PlanningOutput(_Contract):
    plan: Plan | None


class OpenQuestion(_Contract):
    question: str = Field(min_length=1, max_length=1000)
    reason: str = Field(min_length=1, max_length=400)
    priority: Literal['high', 'medium', 'low']


class KnowledgeOutput(_Contract):
    found_content: bool
    # Historical wire name: these opaque host-issued tokens are used for both
    # OKF and Chroma, NOT repository paths or externally invented source IDs.
    selected_okf_tokens: list[str]
    warnings: list[str] = Field(default_factory=list)
    reason_code: Literal['selected', 'not_found', 'not_applicable'] = 'selected'
    coverage: Literal['complete', 'partial', 'unknown'] = 'unknown'
    covered_aspects: list[str] = Field(default_factory=list)
    open_questions: list[OpenQuestion] = Field(default_factory=list)
    reason: str | None = None

    @model_validator(mode='after')
    def check_selection(self):
        from cli_agent.context.agent_knowledge import _validate_coverage
        if self.found_content != bool(self.selected_okf_tokens):
            raise ValueError('A positive selection requires tokens; a negative selection must not select tokens.')
        if self.found_content != (self.reason_code == 'selected'):
            raise ValueError('Selection and reason_code disagree.')
        error = _validate_coverage(self.model_dump(exclude_none=True))
        if error:
            raise ValueError(error)
        return self


class EvidenceValidationOutput(_Contract):
    status: Literal['supported', 'contradicted', 'insufficient_sources']
    reason: str = Field(min_length=1, max_length=1000)

    @model_validator(mode='after')
    def check_reason(self):
        if not self.reason.strip():
            raise ValueError('A reason is required.')
        return self


class SubAgentOutput(_Contract):
    status: Literal['completed', 'partial', 'blocked', 'failed']
    summary: str = Field(max_length=4000)
    evidence_ids: list[str] = Field(max_length=16)
    confidence: Literal['high', 'medium', 'low']
    uncertainties: list[Annotated[str, Field(max_length=500)]] = Field(max_length=16)

    @model_validator(mode='after')
    def check_ids(self):
        if len(set(self.evidence_ids)) != len(self.evidence_ids) or (self.status == 'completed' and not self.evidence_ids):
            raise ValueError('Completed work requires unique new evidence IDs.')
        return self


@dataclass(frozen=True)
class PlanningDependencies:
    """Plan, task and knowledge handoff are messages, not hidden deps."""


@dataclass(frozen=True)
class KnowledgeDependencies:
    """A run-owned registry view; values are host-issued, read source tokens."""
    known_tokens: set[str] = field(default_factory=set)
    # Session-bound retrieval fills the host-assembled payload after success.
    retrieved: dict = field(default_factory=dict)


@dataclass(frozen=True)
class MainDependencies:
    """Main gets task, plan and retrieved text through native messages."""


@dataclass(frozen=True)
class ImageExtractionDependencies:
    """Image input is native BinaryContent, not implicit filesystem access."""


@dataclass(frozen=True)
class EvidenceValidationDependencies:
    """Source snapshots are explicit messages."""


@dataclass(frozen=True)
class SubAgentDependencies:
    """Evidence registry view for independently executed agents."""
    new_evidence_ids: set[str] = field(default_factory=set)
    evidences: dict = field(default_factory=dict)


PHASE_CONTRACTS = {
    'planning': (PlanningDependencies, PlanningOutput),
    'knowledge': (KnowledgeDependencies, KnowledgeOutput),
    'main': (MainDependencies, str),
    'image_extraction': (ImageExtractionDependencies, str),
    'evidence_validation': (EvidenceValidationDependencies, EvidenceValidationOutput),
    'sub': (SubAgentDependencies, SubAgentOutput),
}
