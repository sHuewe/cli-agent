"""Main and delegated conversation phase policies.

The shared runner owns admission and graph execution. Only conversational
phases use product evidence and the session-wide request tool budget.
"""
from __future__ import annotations

import json

from pydantic_ai import ModelRetry

from cli_agent.evidence.capability import ADD_EVIDENCE_TOOL_NAME
from cli_agent.native.phase_contracts import SubAgentDependencies
from cli_agent.native.provider import product_tool_definition
from cli_agent.native.runtime import PhaseFinished, ProductPhase
from cli_agent.native.tool_deferring import ACTIVATE_TOOLS, ToolDeferring, inject_catalog
from cli_agent.platform.artifact_publication import PUBLISH_TOOL, PUBLISH_TOOL_NAME
from cli_agent.runtime.sandbox_tools import is_sandbox_tool_name
from cli_agent.runtime.skills import SKILL_TOOL_NAMES
from cli_agent.settings.knowledge_defaults import DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS
from cli_agent.state.sub_runs import START_SUB_RUN, SUB_RUN_SOFT_TOOL_LIMIT, sub_run_tool


def _name(tool):
    return tool["function"]["name"]


class ConversationPhase(ProductPhase):
    trusted_tool_results = True

    def __init__(self, agent, **kwargs):
        super().__init__(agent, **kwargs)
        self.request_limit = getattr(agent, "_request_tool_limit", None)
        self._deferring = None

    def prepare_managed_graph(self):
        role = "sub_run" if self.phase == "sub" else "main"
        # Explicit Flow allowlists already curate the schemas; never add a
        # control tool that the Flow did not authorize.
        if (getattr(self.agent, f"{role}_tool_deferring", False)
                and getattr(self.agent, "_flow_tool_allowlist", None) is None):
            self._deferring = ToolDeferring(getattr(self.agent, f"{role}_always_visible_tools", ()))

    def _authorized_catalog(self):
        enabled = getattr(self.agent, "_tool_is_enabled", None)
        return [t for t in super().get_tools() if enabled is None or enabled(_name(t))]

    def _deferring_available(self):
        # The soft worker limit reserves only Evidence calls, not discovery.
        return (self._deferring is not None
                and getattr(self.agent, "_flow_tool_allowlist", None) is None
                and (self.phase != "sub" or self.state.tool_calls < SUB_RUN_SOFT_TOOL_LIMIT))

    def get_tools(self):
        if not self._deferring_available():
            return super().get_tools()
        return self._deferring.offer(self._authorized_catalog())

    def internal_tool_handlers(self):
        if self._deferring is None:
            return {}
        return {ACTIVATE_TOOLS: self._activate_tools}

    async def _activate_tools(self, agent, raw_arguments, messages, call_id):
        return self._deferring.activate(raw_arguments, self._authorized_catalog())

    def observe_tool_discovery(self, snapshot):
        """Publish diagnostics to the matching conversation role, not the model."""

    async def prepare_request(self, tools, projected, output_tools=(), text_output=None):
        tools, projected = await super().prepare_request(tools, projected, output_tools, text_output)
        rows = []
        visible = {t.name for t in tools}
        if self._deferring_available() and ACTIVATE_TOOLS in visible:
            rows = self._deferring.catalogue(self._authorized_catalog(), visible)
            projected = inject_catalog(projected, rows)
        # Reuse the exact rows injected into this model request. Never treat
        # omitted tools (e.g. at the budget limit) as discoverable.
        snapshot = (self._deferring.snapshot(visible | {t.name for t in output_tools}, rows)
                    if self._deferring is not None else None)
        self.observe_tool_discovery(snapshot)
        return tools, projected

    async def prepare_model_input(self):
        # Both managed conversation phases use the session's cooperative
        # checkpoint before rebuilding their model-visible input.
        checkpoint = getattr(self.agent, "_run_pause_checkpoint", None)
        if checkpoint is not None:
            await checkpoint()

    def dynamic_skill_tools(self):
        return self.agent._skill_tools() if hasattr(self.agent, "_skill_tools") else []

    def augment_catalog(self, offered, dynamic):
        return offered

    def phase_tools(self):
        agent = self.agent
        # The live skill/sandbox catalog replaces stale definitions from
        # the initial phase offer. Delegates restrict it to their scope.
        offered = [t for t in self.tools if _name(t) not in SKILL_TOOL_NAMES
                   and not is_sandbox_tool_name(_name(t))]
        dynamic = self.dynamic_skill_tools()
        offered.extend(dynamic)
        offered = self.augment_catalog(offered, dynamic)
        if getattr(agent, "_knowledge_reentry_calls", 0) >= getattr(
                agent, "max_additional_knowledge_calls", DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS):
            offered = [t for t in offered if _name(t) != "knowledge_reentry__request_additional_knowledge"]
        if self.request_limit is not None and getattr(agent, "_request_tool_calls", 0) >= self.request_limit:
            return []
        return offered


class MainPhase(ConversationPhase):
    phase = "main"

    def augment_catalog(self, offered, dynamic):
        if (any(is_sandbox_tool_name(_name(t)) for t in dynamic)
                and self.agent._tool_is_enabled(PUBLISH_TOOL_NAME)
                and not any(_name(t) == PUBLISH_TOOL_NAME for t in offered)):
            offered.append(PUBLISH_TOOL)
        return [sub_run_tool(self.agent) if _name(t) == START_SUB_RUN else t for t in offered]

    async def skill_section(self):
        from cli_agent.native.skill_snapshots import render_active_skills
        manager = getattr(self.agent, "_skills", None)
        rendered = await render_active_skills(getattr(manager, "active", {}))
        return self.agent._skill_prompt_section(rendered_skills=rendered)

    async def prepare_model_input(self):
        await super().prepare_model_input()
        if self.messages and self.messages[0].get("role") == "system" and hasattr(self.agent, "_skill_prompt_section"):
            section = await self.skill_section()
            system = self.messages[0]
            base = system.setdefault("_meta", {}).setdefault("skill_base_prompt", system["content"])
            system["content"] = base + ("\n\n" + section if section else "")

    def observe_tools(self, tools):
        self.agent._last_working_tools = [product_tool_definition(t) for t in tools]

    def observe_tool_discovery(self, snapshot):
        self.agent._last_working_tool_discovery = snapshot

    def flow_contract(self):
        return getattr(self.agent, "_flow_output_contract", None)

    async def session_instructions(self):
        section = await self.skill_section()
        return self.messages[0]["content"] + ("\n\n" + section if section else "")

    def validate_exported(self, output):
        # The independently executed SDK graph has no outer ask() JSON repair.
        if not isinstance(output, str) or not output.strip():
            raise ModelRetry("Return a nonempty answer.")
        if self.agent.response_format == "json":
            from cli_agent.runtime.agent_conversation import _normalize_json_response
            from cli_agent.models.json_contract import json_contract_error
            output, error = _normalize_json_response(output)
            if error is None and self.agent.output_schema is not None:
                error = json_contract_error(output, self.agent.output_schema)
            if error is not None:
                raise ModelRetry("Return JSON satisfying the configured response contract: " + error)
        return output


class SubPhase(ConversationPhase):
    phase = "sub"

    def dynamic_skill_tools(self):
        allowed = {_name(t) for t in self.tools}
        return [t for t in super().dynamic_skill_tools() if _name(t) in allowed]

    def phase_tools(self):
        offered = super().phase_tools()
        if self.state.tool_calls >= SUB_RUN_SOFT_TOOL_LIMIT:
            return [t for t in offered if _name(t) == ADD_EVIDENCE_TOOL_NAME]
        return offered

    def finish_empty(self):
        # Stop on consecutive empty answers rather than restarting the full
        # child graph. Only return findings already accepted by the registry.
        ids = sorted(self.native_tokens())[:16]
        raise PhaseFinished(json.dumps({
            "status": "partial" if ids else "failed",
            "summary": "The sub-run model returned consecutive empty responses.",
            "evidence_ids": ids, "confidence": "low",
            "uncertainties": ["The assigned investigation could not be completed."],
        }, ensure_ascii=False))

    def before_tool_batch(self, calls):
        if ((self.state.tool_calls < SUB_RUN_SOFT_TOOL_LIMIT
                and self.state.tool_calls + len(calls) > SUB_RUN_SOFT_TOOL_LIMIT)
                or (self.state.tool_calls >= SUB_RUN_SOFT_TOOL_LIMIT
                    and any(c.get("function", {}).get("name") != ADD_EVIDENCE_TOOL_NAME for c in calls))):
            evidence = getattr(self.agent, "_evidence_state", None)
            inherited = set(getattr(evidence, "_sub_run_inherited_ids", set()))
            raise PhaseFinished(json.dumps({
                "status": "partial", "summary": "The sub-run reached its soft tool budget.",
                "evidence_ids": [i for i in getattr(evidence, "evidences", {}) if i not in inherited][:16],
                "confidence": "low", "uncertainties": ["Further work requires a separate sub-run."],
            }, ensure_ascii=False))

    def observe_tools(self, tools):
        for run in reversed(getattr(self.agent, "_sub_runs", [])):
            if run["messages"] is self.messages:
                run["tools"] = [product_tool_definition(t) for t in tools]
                break

    def observe_tool_discovery(self, snapshot):
        for run in reversed(getattr(self.agent, "_sub_runs", [])):
            if run["messages"] is self.messages:
                run["tool_discovery"] = snapshot
                break

    def native_tokens(self):
        evidence = getattr(self.agent, "_evidence_state", None)
        return set(getattr(evidence, "evidences", {})) - set(getattr(evidence, "_sub_run_inherited_ids", ()))

    def native_dependencies(self):
        deps = SubAgentDependencies()
        return deps, deps.new_evidence_ids

    def validate_native(self, output):
        from cli_agent.state.sub_runs import validate_sub_result
        try:
            validate_sub_result(output.model_dump_json(), self.native_tokens())
        except ValueError as exc:
            raise ModelRetry(str(exc)) from exc
        return output
