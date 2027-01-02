"""Public phase I/O contracts; no raw cli-agent session is exported.

The host still owns authorization, provenance, message history and persistence.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cli_agent.evidence.validation import EvidenceValidationOutput as EvidenceValidationOutput


class _Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, revalidate_instances='always')


class PlanStep(_Contract):
    id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$')
    description: str = Field(min_length=1, max_length=320)
    status: Literal['pending']


class Plan(_Contract):
    goal: str = Field(min_length=1, max_length=300)
    steps: list[PlanStep] = Field(min_length=1, max_length=16)

    @field_validator(
        'steps', mode='before',
        json_schema_input_type=Annotated[
            list[Annotated[str, Field(min_length=1, max_length=320)]],
            Field(min_length=1, max_length=16),
        ],
    )
    @classmethod
    def assign_step_ids(cls, value):
        # The model-facing schema requests only descriptions. Keep the
        # normalized SDK result and accept legacy fully validated pending
        # step objects (e.g. existing SDK replacements and serialized plans).
        if isinstance(value, list) and len(value) > 16:
            raise ValueError("Plan requires at most 16 steps.")
        if isinstance(value, list) and all(isinstance(step, str) for step in value):
            return [
                {'id': f'step_{index}', 'description': step, 'status': 'pending'}
                for index, step in enumerate(value, 1)
            ]
        return value

    @model_validator(mode='after')
    def check_plan(self):
        from cli_agent.state.plan import validate_plan
        validate_plan(self.model_dump())
        return self


class PlanningOutput(_Contract):
    plan: Plan | None


class OpenQuestion(_Contract):
    question: str = Field(min_length=1, max_length=1000)
    reason: str = Field(min_length=1, max_length=400)
    priority: Literal['high', 'medium', 'low']

    @field_validator('question', 'reason')
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError('Open questions require a nonempty question and reason.')
        return value


class KnowledgeOutput(_Contract):
    """Backend-independent selection; only the host assembles source content."""

    source_refs: list[str] = Field(max_length=200)
    summary: str = Field(default="", max_length=4000)
    coverage: Literal['complete', 'partial', 'unknown'] = 'unknown'
    open_questions: list[OpenQuestion] = Field(default_factory=list, max_length=8)

    @model_validator(mode='after')
    def check_selection(self):
        if len(set(self.source_refs)) != len(self.source_refs):
            raise ValueError('Select unique source_refs.')
        # Retain the former SDK's stricter advisory consistency checks.
        if self.coverage == 'complete' and (not self.source_refs or self.open_questions):
            raise ValueError('Complete coverage requires selected sources and no open questions.')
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
    """A run-owned registry view; values are host-issued source references."""
    known_source_refs: set[str] = field(default_factory=set)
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
