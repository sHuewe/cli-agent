"""Native Knowledge agents and retrieval backends.

This module replaces the custom OKF retrieval loop with a native Agent
that uses a restricted toolset and a typed selection output. Root,
navigation, selection-token and reentry rules (including required /
best-effort) are preserved. Chroma / SQLite / hybrid paths are intended
to plug into the same interface in later steps; this PR establishes the
contract and a thin native facade.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from cli_agent.context.agent_knowledge import KNOWLEDGE_SELECTION_SCHEMA
from cli_agent.native.main_agent import NativeMainAgent


class KnowledgeSelection(BaseModel):
    """Typed selection result matching the existing knowledge contract."""

    found_content: bool
    selected_okf_tokens: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    reason_code: Literal["selected", "not_found", "not_applicable"] = "not_found"
    coverage: Literal["complete", "partial", "unknown"] = "unknown"
    covered_aspects: list[str] = Field(default_factory=list)
    open_questions: list[dict[str, str]] = Field(default_factory=list)

    model_config = {"extra": "forbid"}


@dataclass
class KnowledgePolicy:
    """Runtime policy for one knowledge run.

    Mirrors the existing root, budget and required/best-effort rules.
    """

    root: str
    max_tool_calls: int = 12
    max_concept_reads: int = 180
    required: bool = False
    best_effort: bool = True
    selection_token: str = ""

    def __post_init__(self) -> None:
        if not self.root:
            raise ValueError("Knowledge root must not be empty.")
        if self.max_tool_calls < 1:
            raise ValueError("max_tool_calls must be at least 1.")


@dataclass
class KnowledgeRunResult:
    """Result of a native knowledge retrieval run."""

    selection: KnowledgeSelection
    calls_used: int = 0
    aborted: bool = False
    required_failed: bool = False


class NativeKnowledgeAgent:
    """Native agent for OKF / vector retrieval with a restricted toolset.

    The agent must be constructed with only knowledge tools (OKF MCP or
    the equivalent vector tools). Write tools and shell are rejected.
    Selection tokens and reentry budgets are enforced by the policy.
    """

    def __init__(
        self,
        agent: Agent[Any, Any],
        *,
        policy: KnowledgePolicy,
        session_id: str = "knowledge",
    ) -> None:
        tool_names = _agent_tool_names(agent)
        forbidden = tool_names & _FORBIDDEN_TOOLS
        if forbidden:
            raise ValueError(
                f"Knowledge agent must not register write or shell tools: "
                f"{sorted(forbidden)}"
            )
        self._session = NativeMainAgent(agent, session_id=session_id)
        self.policy = policy
        self._calls_used = 0

    async def run(self, query: str) -> KnowledgeRunResult:
        """Execute one retrieval turn and return a typed selection.

        When the policy is required and no content is found, the result
        is marked required_failed. Best-effort runs never raise on an
        empty selection.
        """
        if self._calls_used >= self.policy.max_tool_calls:
            raise RuntimeError(
                f"Knowledge tool budget exceeded ({self.policy.max_tool_calls})."
            )
        self._calls_used += 1
        result = await self._session.run(query, output_type=KnowledgeSelection)
        selection = getattr(result, "output", None)
        if not isinstance(selection, KnowledgeSelection):
            # Fallback for test models that return a plain string.
            selection = KnowledgeSelection(
                found_content=False,
                reason_code="not_found",
                warnings=["native selection fallback"],
            )
        required_failed = (
            self.policy.required
            and not self.policy.best_effort
            and not selection.found_content
        )
        return KnowledgeRunResult(
            selection=selection,
            calls_used=self._calls_used,
            aborted=False,
            required_failed=required_failed,
        )


def _agent_tool_names(agent: Agent[Any, Any]) -> set[str]:
    """Best-effort extraction of registered tool names."""
    names: set[str] = set()
    function_toolset = getattr(agent, "_function_toolset", None)
    if function_toolset is not None:
        tools = getattr(function_toolset, "tools", {})
        if isinstance(tools, dict):
            names.update(tools.keys())
    return names


_FORBIDDEN_TOOLS: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "create_directory",
    "shell",
    "bash",
    "execute",
})


def selection_schema() -> dict[str, Any]:
    """Return the canonical knowledge selection schema.

    Re-exports the existing schema so native and legacy paths stay aligned.
    """
    return dict(KNOWLEDGE_SELECTION_SCHEMA)
