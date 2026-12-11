from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from cli_agent.runtime.planning import (
    REENTRY, PlanningResult, _parse_plan, build_planning_handoff,
    planning_context_snapshot, run_planning,
)
from cli_agent.state.evidence_state import EvidenceState
from cli_agent.state.evidence_tools import PLAN_TOOL_NAME


def _tool(name, properties=None):
    properties = properties or {}
    return {"type": "function", "function": {
        "name": name, "description": name,
        "parameters": {"type": "object", "properties": properties,
                       "required": list(properties), "additionalProperties": False},
    }}


def _call(name, arguments, call_id="call-1"):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": call_id, "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments),
        }},
    ]}


def _answer(plan=None):
    return {"role": "assistant", "content": json.dumps({"plan": plan})}


PLAN = {"goal": "Analyze requirements", "steps": [
    {"id": "requirements", "description": "Check prerequisites", "status": "pending"},
]}


class ScriptedModel:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    async def chat(self, *, messages, tools):
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        response = next(self.responses)
        return copy.deepcopy(response)


class SkillHarness:
    def __init__(self):
        self.active = {}
        self.calls = []

    def prompt_section(self, *, can_activate, can_execute_scripts):
        assert can_execute_scripts is False
        return "Active skill guidance: " + json.dumps(self.active)

    def call(self, name, args):
        self.calls.append((name, args))
        if name == "agent__activate_skill":
            self.active[args["name"]] = "Use documented prerequisites."
            return '{"status":"active"}'
        return "Original skill resource."


class PlanningHarness:
    def __init__(self, responses, *, limit=5, budget=10, knowledge=True, evidence=True):
        self.model_client = ScriptedModel(responses)
        self.max_additional_knowledge_calls = limit
        self.max_planning_tool_calls = budget
        self.mcp_tool_timeout = 600
        self._knowledge_reentry_calls = 0
        self._knowledge_session = object() if knowledge else None
        self._vector_session = None
        self._okf_enabled = True
        self._flow_tool_allowlist = None
        self._disabled_tools = set()
        self._skills = SkillHarness()
        self._evidence_state = EvidenceState() if evidence else None
        self._tool_routes = {REENTRY: (self, "request_additional_knowledge", object())}
        self.history = [{"role": "user", "content": "Prior scope"}]
        self.questions = []
        self.dumps = []

    def _tool_is_enabled(self, name):
        return name not in self._disabled_tools and (
            self._flow_tool_allowlist is None or name in self._flow_tool_allowlist
        )

    def _model_tools(self):
        tools = [
            _tool(REENTRY, {"question": {"type": "string"}}),
            _tool("agent__activate_skill", {"name": {"type": "string"}}),
            _tool("os__write_file"), _tool("agent__execute_code"),
            _tool("agent__add_evidence"), _tool(PLAN_TOOL_NAME),
        ]
        if self._skills.active:
            tools.append(_tool("agent__read_skill_resource", {
                "skill": {"type": "string"}, "path": {"type": "string"},
            }))
        return [tool for tool in tools if self._tool_is_enabled(tool["function"]["name"])]

    def _reference_context_payload(self, *, knowledge):
        assert knowledge is None
        return {"local_reference_file": {"content": "User-supplied context"}}

    async def call_tool(self, name, args):
        assert name == "request_additional_knowledge"
        assert self._planning_active
        self._knowledge_reentry_calls += 1
        self.questions.append(args["question"])
        knowledge = {
            "found_content": True,
            "content": [{"concept": "requirements.md", "content": "Original source text"}],
            "coverage": "partial",
            "open_questions": [{"question": "Which inputs?", "reason": "Missing detail", "priority": "high"}],
            "termination_reason": "completed", "retrieval_incomplete": False,
        }
        if len(self.questions) > 1:
            knowledge["content"].append({"concept": "inputs.md", "content": "Original inputs"})
        return SimpleNamespace(structuredContent={"status": "ok", "knowledge": knowledge}, isError=False)

    def _dump_context(self, messages, *, phase):
        assert phase == "planning"

    def _dump_value(self, name, value):
        self.dumps.append((name, value))


def test_adaptive_planning_handoff_preserves_sources_and_reuses_plan_state():
    agent = PlanningHarness([
        _call("agent__activate_skill", {"name": "planning"}),
        _call("agent__read_skill_resource", {"skill": "planning", "path": "guide.md"}),
        _call(REENTRY, {"question": "Which requirements?"}),
        _call(REENTRY, {"question": "Which inputs?"}),
        _answer(PLAN),
    ])
    result = asyncio.run(run_planning(agent, "Analyze a complex process"))
    assert result.status == "completed"
    assert result.plan == PLAN
    assert agent.questions == ["Which requirements?", "Which inputs?"]
    assert agent._knowledge_reentry_calls == 2
    for _, tools in agent.model_client.calls:
        assert {tool["function"]["name"] for tool in tools} <= {
            REENTRY, "agent__activate_skill", "agent__read_skill_resource",
        }
    first_messages, _ = agent.model_client.calls[0]
    assert "User-supplied context" in json.dumps(first_messages)
    assert "Prior scope" in json.dumps(first_messages)
    assert "Use documented prerequisites" in agent.model_client.calls[1][0][0]["content"]
    assert "Original source text" in json.dumps(agent.model_client.calls[3][0])
    assert "Which inputs?" in json.dumps(agent.model_client.calls[3][0])
    handoff = build_planning_handoff(agent, result)
    payload = json.loads(handoff.split("\n", 1)[1])
    assert agent._evidence_state.plan == PLAN
    assert payload["plan_installed_in_evidence_state"] is True
    assert [item["concept"] for item in payload["retrieved_okf_knowledge"]] == [
        "requirements.md", "inputs.md",
    ]
    assert len(payload["knowledge_requests"]) == 2
    assert payload["knowledge_requests"][1]["source_paths"] == [
        ["retrieved_okf_knowledge", 0], ["retrieved_okf_knowledge", 1],
    ]
    refs = payload["context_source_refs"]
    assert len(refs) == 3
    assert all(item["path"][0] != "knowledge_requests" for item in refs)
    assert all(item["source_ref"].startswith("C") for item in refs)
    assert "Original skill resource." in handoff
    snapshot = planning_context_snapshot(agent)
    assert snapshot["status"] == "completed"
    assert snapshot["model_call_count"] == 5
    assert snapshot["tool_calls"] == 4
    assert snapshot["knowledge_calls"] == 2


def test_planning_reserves_reentry_and_never_executes_unoffered_tools():
    agent = PlanningHarness([
        _call("os__write_file", {}),
        _call(REENTRY, {"question": "First"}),
        _call(REENTRY, {"question": "Should not run"}),
        _answer(PLAN),
    ], limit=2)
    result = asyncio.run(run_planning(agent, "Complex task"))
    assert result.status == "completed"
    assert agent.questions == ["First"]
    assert agent._knowledge_reentry_calls == 1
    assert "Tool not offered in planning" in json.dumps(agent.model_client.calls[1][0])
    assert REENTRY not in {tool["function"]["name"] for tool in agent.model_client.calls[2][1]}
    assert agent._skills.calls == []


@pytest.mark.parametrize("knowledge,policy", [(False, None), (True, set()), (True, {REENTRY})])
def test_planning_knowledge_requires_available_permitted_backend(knowledge, policy):
    agent = PlanningHarness([_answer()], knowledge=knowledge, evidence=False)
    agent._flow_tool_allowlist = policy
    result = asyncio.run(run_planning(agent, "Simple task"))
    assert result.status == "completed"
    assert result.plan is None
    assert agent.questions == []
    assert REENTRY not in {tool["function"]["name"] for tool in agent.model_client.calls[0][1]}


def test_planning_budget_finalization_and_failure_retains_original_knowledge():
    agent = PlanningHarness([
        _call(REENTRY, {"question": "First"}),
        {"role": "assistant", "content": "Not JSON"},
        {"role": "assistant", "content": "Still not JSON"},
    ], budget=1, evidence=False)
    result = asyncio.run(run_planning(agent, "Complex task"))
    assert result.status == "failed"
    assert result.plan is None
    assert agent.questions == ["First"]
    assert agent.model_client.calls[1][1] == agent.model_client.calls[2][1] == []
    assert "Original source text" in build_planning_handoff(agent, result)


def test_planning_handoff_without_evidence_and_chroma_deduplication():
    agent = PlanningHarness([], evidence=False)
    record = {"id": "chunk-1", "source": "guide", "content": "Original chunk"}
    result = PlanningResult(plan=PLAN, knowledge=[
        {"question": question, "status": "ok", "knowledge": {
            "backend": "chroma", "found_content": True, "content": [record],
        }}
        for question in ("First", "Second")
    ])
    payload = json.loads(build_planning_handoff(agent, result).split("\n", 1)[1])
    assert payload["initial_plan"] == PLAN
    assert payload["retrieved_chroma_knowledge"] == [record]
    assert "context_source_refs" not in payload


def test_planning_rejects_completed_or_malformed_plan():
    plan = copy.deepcopy(PLAN)
    plan["steps"][0]["status"] = "completed"
    with pytest.raises(ValueError):
        _parse_plan(json.dumps({"plan": plan}))
    with pytest.raises(ValueError):
        _parse_plan(json.dumps({"plan": PLAN, "answer": "Final answer"}))


def test_planning_handoff_preserves_incomplete_gap_without_evidence_reference():
    agent = PlanningHarness([])
    gap = {"question": "Missing detail?", "reason": "Not explored.", "priority": "high"}
    result = PlanningResult(knowledge=[{
        "question": "Focused question", "status": "incomplete", "knowledge": {
            "backend": "chroma", "found_content": False,
            "reason_code": "retrieval_incomplete", "retrieval_incomplete": True,
            "termination_reason": "tool_budget", "coverage": "unknown",
            "open_questions": [gap],
        },
    }])
    payload = json.loads(build_planning_handoff(agent, result).split("\n", 1)[1])
    assert payload["knowledge_requests"][0]["status"] == "incomplete"
    assert payload["knowledge_requests"][0]["open_questions"] == [gap]
    assert payload["knowledge_requests"][0]["termination_reason"] == "tool_budget"
    assert payload["knowledge_requests"][0]["source_paths"] == []
    assert "context_source_refs" not in payload
