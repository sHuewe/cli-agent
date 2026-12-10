from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from cli_agent.runtime.agent_prompts import KNOWLEDGE_SYSTEM_PROMPT
from cli_agent.context.agent_knowledge import (
    _KnowledgeRunState,
    _assemble_knowledge_payload,
    _fallback_knowledge_selection,
    _validate_knowledge_selection,
)
from cli_agent.context.agent_knowledge_support import _knowledge_allowed_calls


def _state_with_concept() -> tuple[_KnowledgeRunState, str]:
    state = _KnowledgeRunState()
    token = state.register_concept(
        {
            "path": "domain/concept.md",
            "kind": "concept",
            "content": "Knowledge",
            "warning": "stale",
        }
    )
    assert token is not None
    return state, token


def test_register_concept_is_stable_and_ignores_non_concepts() -> None:
    state = _KnowledgeRunState()
    assert state.register_concept({"path": "index.md", "kind": "index"}) is None

    document = {"path": "a.md", "kind": "concept", "content": "A"}
    first = state.register_concept(document)
    second = state.register_concept(document)

    assert first is not None
    assert first == second
    assert first.startswith("OKFSEL-")
    assert state.concepts[first] == document


def test_add_allowed_calls_merges_tool_sets() -> None:
    state = _KnowledgeRunState()
    state.add_allowed_calls({"a": {"knowledge_read"}})
    state.add_allowed_calls({"a": {"knowledge_index"}, "b": {"knowledge_read"}})
    assert state.allowed_calls == {
        "a": {"knowledge_read", "knowledge_index"},
        "b": {"knowledge_read"},
    }


def test_synthesized_index_entries_are_allowed_for_followup_calls() -> None:
    result = SimpleNamespace(
        structuredContent={
            "directory": "area",
            "source": "synthesized",
            "entries": [
                {
                    "kind": "concept",
                    "path": "area/concept.md",
                    "next_tool": "knowledge_read",
                },
                {
                    "kind": "directory",
                    "path": "area/nested",
                    "next_tool": "knowledge_index",
                },
            ],
            "internal_links": [],
        }
    )

    assert _knowledge_allowed_calls(result) == {
        "area/concept.md": {"knowledge_read"},
        "area/nested": {"knowledge_index"},
    }


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("not json", "not a valid JSON"),
        ("[]", "not a JSON object"),
        (json.dumps({"found_content": "yes", "selected_okf_tokens": []}), "a boolean"),
        (json.dumps({"found_content": True, "selected_okf_tokens": "x"}), "list of strings"),
        (json.dumps({"found_content": False, "selected_okf_tokens": [], "warnings": "x"}), "warnings"),
        (json.dumps({"found_content": True, "selected_okf_tokens": []}), "is missing"),
        (json.dumps({"found_content": False, "selected_okf_tokens": ["x"]}), "must be empty"),
        (json.dumps({"found_content": False, "selected_okf_tokens": [], "reason_code": "other"}), "reason_code"),
    ],
)
def test_validate_knowledge_selection_rejects_invalid_shapes(answer: str, expected: str) -> None:
    _selection, error = _validate_knowledge_selection(answer, _KnowledgeRunState())
    assert error is not None
    assert expected in error


def test_validate_selection_accepts_known_token_and_rejects_unknown_token() -> None:
    state, token = _state_with_concept()
    valid = json.dumps(
        {
            "found_content": True,
            "selected_okf_tokens": [token],
            "warnings": [],
        }
    )
    selection, error = _validate_knowledge_selection(valid, state)
    assert error is None
    assert selection is not None

    invalid = json.dumps(
        {
            "found_content": True,
            "selected_okf_tokens": ["OKFSEL-UNKNOWN"],
            "warnings": [],
        }
    )
    _selection, error = _validate_knowledge_selection(invalid, state)
    assert error is not None
    assert "any successfully read concept" in error


def test_validate_not_applicable_only_before_followup_and_not_found_requires_concept() -> None:
    state = _KnowledgeRunState()
    not_applicable = json.dumps(
        {
            "found_content": False,
            "selected_okf_tokens": [],
            "reason_code": "not_applicable",
        }
    )
    assert _validate_knowledge_selection(not_applicable, state)[1] is None

    state.successful_followup_calls = 1
    assert "only allowed before" in (_validate_knowledge_selection(not_applicable, state)[1] or "")

    empty = _KnowledgeRunState()
    not_found = json.dumps(
        {
            "found_content": False,
            "selected_okf_tokens": [],
            "reason_code": "not_found",
        }
    )
    assert "at least one" in (_validate_knowledge_selection(not_found, empty)[1] or "")

    with_concept, _ = _state_with_concept()
    assert _validate_knowledge_selection(not_found, with_concept)[1] is None


def test_fallback_prefers_valid_tokens_from_invalid_response() -> None:
    state, token = _state_with_concept()
    fallback = _fallback_knowledge_selection(
        {
            "selected_okf_tokens": ["bad", token, token],
            "warnings": ["one", "one", 7],
        },
        state,
        reason="invalid",
    )
    assert fallback["found_content"] is True
    assert fallback["selected_okf_tokens"] == [token]
    assert fallback["warnings"] == ["one"]
    assert fallback["agent_fallback"]["strategy"] == "valid_tokens_from_invalid_response"


def test_fallback_uses_all_read_concepts_or_reports_incomplete_retrieval() -> None:
    state, token = _state_with_concept()
    fallback = _fallback_knowledge_selection(None, state, reason="empty")
    assert fallback["selected_okf_tokens"] == [token]
    assert fallback["agent_fallback"]["strategy"] == "all_read_concepts"

    empty = _fallback_knowledge_selection(None, _KnowledgeRunState(), reason="empty")
    assert empty["found_content"] is False
    assert empty["reason_code"] == "retrieval_incomplete"
    assert empty["agent_fallback"]["strategy"] == "no_read_concepts"


def test_assemble_payload_deduplicates_tokens_and_warnings() -> None:
    state, token = _state_with_concept()
    payload = _assemble_knowledge_payload(
        {
            "selected_okf_tokens": [token, token],
            "warnings": ["global", "global"],
        },
        state.concepts,
    )
    assert payload == {
        "found_content": True,
        "content": [
            {
                "concept": "domain/concept.md",
                "content_type": "full",
                "content": "Knowledge",
            }
        ],
        "warnings": ["global", "domain/concept.md: stale"],
        "coverage": "unknown", "covered_aspects": [], "open_questions": [],
        "termination_reason": "completed", "retrieval_incomplete": False,
    }


@pytest.mark.parametrize(
    "selection,match",
    [
        ({"selected_okf_tokens": []}, "no selected"),
        ({"selected_okf_tokens": [7]}, "invalid OKF token"),
        ({"selected_okf_tokens": ["missing"]}, "unknown OKF tokens"),
        ({"selected_okf_tokens": ["known"], "warnings": "bad"}, "invalid warnings"),
    ],
)
def test_assemble_payload_rejects_invalid_selection(selection: dict, match: str) -> None:
    concepts = {"known": {"path": "known.md", "content": "x"}}
    with pytest.raises(RuntimeError, match=match):
        _assemble_knowledge_payload(selection, concepts)


def test_knowledge_system_prompt_forbids_repository_hallucination() -> None:
    assert "Never invent repository facts" in KNOWLEDGE_SYSTEM_PROMPT
    assert "Topical plausibility" in KNOWLEDGE_SYSTEM_PROMPT
    assert "Do not fill knowledge gaps with guesses" in KNOWLEDGE_SYSTEM_PROMPT


def test_navigation_references_are_stable_and_bound_to_tool_and_discovery() -> None:
    state = _KnowledgeRunState(
        use_navigation_refs=True, navigation_tools={"knowledge_index", "knowledge_read"},
        allowed_calls={"area": {"knowledge_index"}, "area/a.md": {"knowledge_read"}},
    )
    raw = {"internal_links": [
        {"path": "area", "next_tool": "knowledge_index", "label": "Area"},
        {"path": "area/a.md", "next_tool": "knowledge_read", "label": "A", "ref": "forged"},
        {"path": "hidden.md", "next_tool": "knowledge_read"},
        {"path": "area/a.md", "next_tool": "knowledge_read", "exists": False},
    ]}
    links = state.navigation_view(raw)["internal_links"]
    assert links[0]["ref"] == "N1"
    assert links[1]["ref"] == "N2"
    assert "path" not in links[1]
    assert "ref" not in links[2] and "ref" not in links[3]
    assert state.navigation_view(raw)["internal_links"][1]["ref"] == "N2"
    assert state.resolve_navigation("knowledge_read", {"ref": "N2"}) == {"path": "area/a.md"}
    assert state.resolve_navigation("knowledge_index", {"ref": "N2"}) is None
    assert state.resolve_navigation("knowledge_read", {"ref": "N9"}) is None
    assert state.resolve_navigation("knowledge_read", {"ref": "N2", "path": "hidden.md"}) is None
    assert state.resolve_navigation("knowledge_read", {"path": "area/a.md"}) is None
    assert raw["internal_links"][1]["ref"] == "forged"
    state.seen_calls.add(("knowledge_read", '{"path":"area/a.md"}'))
    assert [item["ref"] for item in state.remaining_navigation()] == ["N1"]


def test_single_json_code_fence_is_accepted_but_not_surrounding_prose() -> None:
    state, token = _state_with_concept()
    answer = json.dumps({"found_content": True, "selected_okf_tokens": [token]})
    selection, error = _validate_knowledge_selection("```json\n" + answer + "\n```", state)
    assert error is None and selection["selected_okf_tokens"] == [token]
    assert _validate_knowledge_selection("Here is JSON: " + answer, state)[1] is not None


def test_coverage_contract_validates_and_preserves_targeted_gaps() -> None:
    from cli_agent.context.agent_knowledge import knowledge_coverage_metadata

    state, token = _state_with_concept()
    selection = {
        "found_content": True, "selected_okf_tokens": [token], "warnings": [],
        "coverage": "partial", "covered_aspects": ["Supported topic"],
        "open_questions": [{"question": "Which prerequisites apply?", "reason": "Sources omit prerequisites.", "priority": "high"}],
        "termination_reason": "invented",
    }
    validated, error = _validate_knowledge_selection(json.dumps(selection), state)
    assert error is None
    assert "termination_reason" not in validated
    payload = _assemble_knowledge_payload(validated, state.concepts)
    assert payload["coverage"] == "partial"
    assert payload["open_questions"] == selection["open_questions"]
    assert payload["termination_reason"] == "completed"
    metadata = knowledge_coverage_metadata(validated, termination_reason="tool_budget", retrieval_incomplete=True)
    assert metadata["termination_reason"] == "tool_budget"
    assert metadata["retrieval_incomplete"] is True
    assert metadata["coverage"] == "partial"
    for invalid in (
        {**selection, "coverage": "complete"},
        {**selection, "open_questions": [{"question": "gap", "reason": "missing", "priority": "urgent"}]},
        {**selection, "covered_aspects": ["x" * 241]},
    ):
        assert _validate_knowledge_selection(json.dumps(invalid), state)[1] is not None
    fallback = _fallback_knowledge_selection(validated, state, reason="invalid selection")
    assert fallback["coverage"] == "unknown"
    assert fallback["open_questions"] == []
    assert fallback["covered_aspects"] == []


def test_okf_default_tool_budget_is_consistent():
    from cli_agent.context.agent_knowledge import _OkfOptions, DEFAULT_OKF_MAX_TOOL_CALLS
    from cli_agent.settings.config import OkfConfig, _okf_config
    from pathlib import Path

    assert DEFAULT_OKF_MAX_TOOL_CALLS == 25
    assert _OkfOptions(repository=Path(".")).max_tool_calls == 25
    assert OkfConfig(repository=".").max_tool_calls == 25
    assert _okf_config({"repository": "."}).max_tool_calls == 25
    assert _okf_config({"repository": ".", "max_tool_calls": 60}).max_tool_calls == 60
