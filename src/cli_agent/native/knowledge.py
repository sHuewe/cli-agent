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
        result = await self._session.run(query, output_type=KnowledgeSelection)
        # Accumulate actual tool calls from the native usage, not facade turns.
        usage = getattr(result, "usage", None)
        tool_calls = int(getattr(usage, "tool_calls", 0) or 0) if usage is not None else 0
        self._calls_used += tool_calls
        if self._calls_used > self.policy.max_tool_calls:
            raise RuntimeError(
                f"Knowledge tool budget exceeded ({self.policy.max_tool_calls})."
            )
        selection = getattr(result, "output", None)
        if not isinstance(selection, KnowledgeSelection):
            selection = KnowledgeSelection(
                found_content=False,
                reason_code="not_found",
                warnings=["native selection fallback"],
            )
        # Validate against the selection contract before accepting.
        error = _validate_selection(selection, issued_tokens=self.policy.selection_token)
        if error:
            selection = KnowledgeSelection(
                found_content=False,
                reason_code="not_found",
                warnings=[error],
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
    """Extract tool names from the function toolset and all constructor toolsets.

    Agents may receive tools through ``Agent(..., toolsets=[...])`` as well
    as through the ``tools=`` argument. Both paths are inspected so that a
    write tool hidden in a composed toolset cannot bypass the check.
    """
    names: set[str] = set()
    function_toolset = getattr(agent, "_function_toolset", None)
    if function_toolset is not None:
        tools = getattr(function_toolset, "tools", {})
        if isinstance(tools, dict):
            names.update(tools.keys())
    for toolset in getattr(agent, "toolsets", ()) or ():
        raw = getattr(toolset, "tools", None)
        if isinstance(raw, dict):
            names.update(raw.keys())
        elif isinstance(raw, (list, tuple, set)):
            names.update(str(n) for n in raw)
    return names


_FORBIDDEN_TOOLS: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "create_directory",
    "shell",
    "bash",
    "execute",
})


def _validate_selection(
    selection: KnowledgeSelection,
    *,
    issued_tokens: str = "",
) -> str | None:
    """Return an error message when the selection violates the contract.

    Mirrors the key rules of ``_validate_knowledge_selection``: a positive
    selection must contain only tokens that were issued for successfully
    read concepts, and a negative selection must not contain tokens.
    """
    if selection.found_content:
        if not selection.selected_okf_tokens:
            return "A selected_okf_tokens selection is missing for found_content: true."
        allowed = {t for t in issued_tokens.split(",") if t} if issued_tokens else set()
        unknown = [t for t in selection.selected_okf_tokens if t not in allowed]
        if unknown:
            return "These tokens do not belong to any successfully read concept: " + ", ".join(unknown)
    elif selection.selected_okf_tokens:
        return "selected_okf_tokens must be empty for found_content: false."
    return None


def selection_schema() -> dict[str, Any]:
    """Return the canonical knowledge selection schema.

    Re-exports the existing schema so native and legacy paths stay aligned.
    """
    return dict(KNOWLEDGE_SELECTION_SCHEMA)
