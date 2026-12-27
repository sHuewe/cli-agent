"""Production Pydantic AI phase runner.

The product owns its trusted source registry, approvals, workspace and public
transcript. Pydantic AI owns the request / tool / output graph. The projection
adapter deliberately sends only the product's authorized model-visible history
(including evidence compaction); native graph history is not persisted as a
second copy of the user's session.
"""
from __future__ import annotations

import asyncio
import copy
import json
import uuid
from typing import Any

from pydantic import TypeAdapter
from pydantic_ai import ModelRetry, RunContext, DeferredToolRequests, DeferredToolResults, ToolFailed
from pydantic_ai.capabilities import HandleDeferredToolCalls
from cli_agent.native.factory import AgentFactory
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import Model
from cli_agent.native.provider import native_tool_definition
from pydantic_ai.toolsets import AbstractToolset, ToolsetTool, ExternalToolset
from pydantic_ai.usage import RequestUsage, UsageLimits

from cli_agent.context.agent_knowledge import (
    _fallback_knowledge_selection, _validate_knowledge_selection,
    MAX_KNOWLEDGE_SELECTION_RETRIES, MAX_PREMATURE_KNOWLEDGE_RETRIES, KNOWLEDGE_SELECTION_SCHEMA,
)
from cli_agent.runtime.agent_loop import _assign_tool_call_ids, dispatch_batch
from cli_agent.runtime.debug_trace import traced_chat
from cli_agent.runtime.knowledge_diagnostics import (
    start_knowledge_model_request, finish_knowledge_model_request,
)
from cli_agent.runtime.skills import SKILL_TOOL_NAMES
from cli_agent.runtime.sandbox_tools import is_sandbox_tool_name
from cli_agent.state.sub_runs import START_SUB_RUN, SUB_RUN_SOFT_TOOL_LIMIT, sub_run_tool
from cli_agent.state.evidence_tools import ADD_EVIDENCE_TOOL_NAME
from cli_agent.evidence.capability import EVIDENCE_TOOL_NAMES
from cli_agent.native.evidence import evidence_capabilities
from cli_agent.native.tool_results import deferred_tool_result
from cli_agent.state.message_visibility import messages_for_model
from cli_agent.platform.artifact_publication import PUBLISH_TOOL_NAME, PUBLISH_TOOL
from cli_agent.platform.telemetry import span, set_attribute
from cli_agent.models.model import ModelRequestError, log_model_call_diagnostics
from cli_agent.security.audit import record_security_event
from cli_agent.security.tool_arguments import parse_tool_arguments
from cli_agent.settings.knowledge_defaults import DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS
from cli_agent.runtime.agent_prompts import KNOWLEDGE_FINALIZATION_GUIDANCE

_ARGS = TypeAdapter(dict[str, Any]).validator


class PhaseFinished(Exception):
    """Product-specific early finalization, not a second model loop."""


class ProjectedModel(Model):
    """Model boundary for product-specific transcript projection and telemetry.

    Production ModelClients use native provider requests; injected SDK/test
    ModelClients can still implement the documented single-request protocol.
    There is no invocation of the old agent loop.
    """

    def __init__(self, phase):
        super().__init__()
        self.phase = phase

    @property
    def model_name(self):
        return str(getattr(self.phase.agent.model_client, "model", "cli-agent"))

    @property
    def system(self):
        return "cli-agent"

    async def request(self, messages, model_settings, model_request_parameters):
        # The native toolset is authoritative: do not advertise tools merely
        # because a caller has supplied a route or an administrative name.
        names = {t.name for t in model_request_parameters.function_tools}
        native_names = getattr(self.phase, "native_evidence_names", frozenset())
        definitions = [t for t in self.phase.offered if t["function"]["name"] in names and t["function"]["name"] not in native_names]
        definitions.extend({"type": "function", "function": {"name": t.name, "description": t.description,
                            "parameters": copy.deepcopy(t.parameters_json_schema)}}
                           for t in model_request_parameters.function_tools if t.name in native_names)
        if native_names:
            from cli_agent.native.provider import product_messages
            message = await self.phase.request(definitions, projected=product_messages(messages))
        else:
            message = await self.phase.request(definitions)
        parts = []
        if message.get("content") and not message.get("tool_calls"):
            parts.append(TextPart(str(message["content"])))
        for call in message.get("tool_calls") or ():
            function = call.get("function") or {}
            # This is only a graph projection, never the arguments for an
            # effect. Even for decoded SDK dictionaries, the native graph
            # must not share mutable objects with the product-owned call.
            # An invalid envelope gets an inert placeholder for routing its
            # rejection; product admission rejects the original arguments.
            try:
                parsed = parse_tool_arguments(function.get("arguments"))
            except ValueError:
                projected = {}
            else:
                projected = copy.deepcopy(parsed)
            parts.append(ToolCallPart(
                str(function.get("name") or ""), projected, call["id"],
            ))
        usage = getattr(self.phase.agent.model_client, "last_usage", None)
        return ModelResponse(parts=parts, model_name=self.model_name, usage=RequestUsage(
            input_tokens=getattr(usage, "input_tokens", 0) or 0,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
        ))


class ProductToolset(AbstractToolset):
    """Live native toolset over the already policy-checked product backends."""

    def __init__(self, phase):
        self.phase = phase

    @property
    def id(self):
        return "cli-agent-policy"

    async def get_tools(self, ctx: RunContext):
        self.phase.offered = self.phase.get_tools()
        result = {}
        for entry in self.phase.offered:
            definition = native_tool_definition(entry, sequential=True, require_schema=False)
            result[definition.name] = ToolsetTool(
                toolset=self, tool_def=definition, max_retries=2, args_validator=_ARGS,
            )
        return result

    async def call_tool(self, name, tool_args, ctx, tool):
        return await self.phase.execute(ctx.tool_call_id, name)



class DeferredProductToolset(ExternalToolset):
    """Offer the live policy catalog as native external tools.

    Effects (including interactive approvals) are resolved through the native
    deferred-call hook, not from an arbitrary individual tool callback.
    """

    def __init__(self, phase):
        super().__init__([], id="cli-agent-policy-effects")
        self.phase = phase

    async def get_tools(self, ctx: RunContext):
        self.phase.offered = self.phase.get_tools()
        native_names = getattr(self.phase, "native_evidence_names", frozenset())
        self.tool_defs = [native_tool_definition(entry, require_schema=False) for entry in self.phase.offered
                          if entry["function"]["name"] not in native_names]
        return await super().get_tools(ctx)


class ProductPhase:
    def __init__(self, agent, *, messages, tools, routes, enabled_server_names,
                 max_tool_calls, phase, knowledge_state, max_concept_reads,
                 state, reserved_tool_call_ids=None):
        self.agent = agent
        self.messages = messages
        self.tools = tools
        self.routes = routes
        self.enabled_server_names = enabled_server_names
        self.max_tool_calls = max_tool_calls
        self.phase = phase
        self.knowledge_state = knowledge_state
        self.max_concept_reads = max_concept_reads
        self.state = state
        self.reserved_tool_call_ids = set(reserved_tool_call_ids or ())
        self.offered = []
        self.pending = None
        self.accepted = []
        self.results = {}
        self.lock = asyncio.Lock()
        self.dispatched = False
        self.rejections = []
        self.selection_only = False
        self.invalid_selections = 0
        self.premature_selections = 0
        self.require_found = False
        self.request_limit = getattr(agent, "_request_tool_limit", None) if phase in {"main", "sub"} else None
        self.last_progress = getattr(knowledge_state, "successful_followup_calls", 0)
        self.stalled_rounds = 0
        self.last_attempt = False
        self.empty_responses = 0
        self.selection_only_rejections = 0
        self.structured_selection_rejected = False
        self.native_evidence_names = frozenset()
        self._native_evidence_active = False
        self.hosted_evidence = None

    def get_tools(self):
        agent, phase = self.agent, self.phase
        offered = list(self.tools)
        if phase in {"main", "sub"}:
            offered = [t for t in offered if t["function"]["name"] not in SKILL_TOOL_NAMES
                       and not is_sandbox_tool_name(t["function"]["name"])]
            if hasattr(agent, "_skill_tools"):
                dynamic = agent._skill_tools()
                if phase == "sub":
                    allowed = {t["function"]["name"] for t in self.tools}
                    dynamic = [t for t in dynamic if t["function"]["name"] in allowed]
                offered.extend(dynamic)
                if (phase == "main" and any(is_sandbox_tool_name(t["function"]["name"]) for t in dynamic)
                        and agent._tool_is_enabled(PUBLISH_TOOL_NAME)
                        and not any(t["function"]["name"] == PUBLISH_TOOL_NAME for t in offered)):
                    offered.append(PUBLISH_TOOL)
            if phase == "main":
                offered = [sub_run_tool(agent) if t["function"]["name"] == START_SUB_RUN else t
                           for t in offered]
            if getattr(agent, "_knowledge_reentry_calls", 0) >= getattr(agent, "max_additional_knowledge_calls", DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS):
                offered = [t for t in offered if t["function"]["name"] != "knowledge_reentry__request_additional_knowledge"]
            if self.request_limit is not None and getattr(agent, "_request_tool_calls", 0) >= self.request_limit:
                offered = []
            if phase == "sub" and self.state.tool_calls >= SUB_RUN_SOFT_TOOL_LIMIT:
                offered = [t for t in offered if t["function"]["name"] == ADD_EVIDENCE_TOOL_NAME]
        if phase == "knowledge" and self.knowledge_state is not None:
            k = self.knowledge_state
            if (self.state.tool_calls >= self.max_tool_calls or k.chroma_budget_exhausted):
                self.selection_only = True
                k.retrieval_limited = True
                k.limit_reason = "context_budget" if k.chroma_budget_exhausted else "tool_budget"
            if self.selection_only:
                offered = []
        permitted = getattr(agent, "_flow_tool_allowlist", None)
        if permitted is not None:
            offered = [t for t in offered if t["function"]["name"] in permitted]
        enabled = getattr(agent, "_tool_is_enabled", None)
        if enabled is not None:
            offered = [t for t in offered if t["function"]["name"] not in EVIDENCE_TOOL_NAMES
                       or enabled(t["function"]["name"])]
        return offered

    async def pause_before_main_request(self):
        if self.phase == "main":
            checkpoint = getattr(self.agent, "_run_pause_checkpoint", None)
            if checkpoint is not None:
                await checkpoint()

    async def prepare_main_prompt(self):
        agent, messages = self.agent, self.messages
        if self.phase == "main" and messages and messages[0].get("role") == "system" and hasattr(agent, "_skill_prompt_section"):
            from cli_agent.native.skill_snapshots import render_active_skills
            manager = getattr(agent, "_skills", None)
            rendered = await render_active_skills(getattr(manager, "active", {}))
            section = agent._skill_prompt_section(rendered_skills=rendered)
            base = messages[0].setdefault("_meta", {}).setdefault("skill_base_prompt", messages[0]["content"])
            messages[0]["content"] = base + ("\n\n" + section if section else "")

    def enable_native_evidence(self):
        if getattr(self.agent, "_evidence_state", None) is not None and self.phase in {"main", "sub"}:
            self.native_evidence_names = EVIDENCE_TOOL_NAMES
            self._native_evidence_active = True

    async def request(self, tools, *, projected=None):
        agent, phase, messages = self.agent, self.phase, self.messages
        if phase == "knowledge" and self.knowledge_state is not None:
            k = self.knowledge_state
            if self.last_attempt:
                progress = k.successful_followup_calls
                if progress == self.last_progress:
                    self.stalled_rounds += 1
                    k.rejected_rounds += 1
                    if k.use_navigation_refs:
                        for call in self.accepted:
                            f = call.get("function") or {}
                            k.record_navigation_rejection(f.get("name"), f.get("arguments"))
                else:
                    self.stalled_rounds = 0
                self.last_progress = progress
                self.last_attempt = False
                if self.stalled_rounds >= 4 and not self.selection_only:
                    k.retrieval_limited = True
                    k.limit_reason = "no_progress"
                    if not k.concepts:
                        raise PhaseFinished(self.fallback(None, "Repeated Knowledge calls made no progress."))
                    self.selection_only = True
                    # This turn's native toolset has already been prepared.
                    # Never execute an offered research tool after finalization.
                    tools = []
                    messages.append({"role": "user", "content": "Repeated Knowledge calls made no progress. "
                                     "Select only existing source tokens. " + KNOWLEDGE_FINALIZATION_GUIDANCE})
            if self.selection_only and not k.concepts:
                raise PhaseFinished(self.fallback(None, "Knowledge budget exhausted before reading a source."))
        if projected is None:
            await self.pause_before_main_request()
            await self.prepare_main_prompt()
            projected = messages_for_model(messages)
        # Capture the actual definitions at the model boundary, not the
        # candidate catalog (get_tools may also be called for policy checks).
        if phase == "main":
            agent._last_working_tools = copy.deepcopy(tools)
        elif phase == "sub":
            for run in reversed(getattr(agent, "_sub_runs", [])):
                if run["messages"] is messages:
                    run["tools"] = copy.deepcopy(tools)
                    break
        if phase == "knowledge" and self.knowledge_state is not None:
            k = self.knowledge_state
            if k.use_navigation_refs and k.rejected_navigation and not self.selection_only:
                projected += [{"role": "user", "content": "Host navigation recovery state: " + json.dumps({
                    "recent_failed_calls": k.rejected_navigation, "unvisited": k.remaining_navigation(),
                }, ensure_ascii=False)}]
        callback = getattr(agent, "event_callback", None) if getattr(agent, "_sdk_event_reporting", False) else None
        event_id = "model_" + uuid.uuid4().hex
        if callback is not None:
            await callback("model_started", {"call_id": event_id, "phase": phase})
        status = "error"
        try:
            with span("llm.request", phase=phase, model=getattr(agent.model_client, "model", "unknown")) as llm_span:
                schema = None
                if (phase == "knowledge" and self.selection_only and self.knowledge_state is not None
                        and self.knowledge_state.use_navigation_refs
                        and getattr(getattr(agent, "_okf_options", None), "structured_selection", False)
                        and getattr(agent.model_client, "supports_structured_output", False)
                        and not self.structured_selection_rejected):
                    schema = KNOWLEDGE_SELECTION_SCHEMA
                if phase == "knowledge":
                    start_knowledge_model_request(agent, projected, tools, **({"response_schema": schema} if schema else {}))
                try:
                    message = await traced_chat(agent, phase, messages=projected, tools=tools,
                                                **({"response_schema": schema} if schema else {}))
                except ModelRequestError as exc:
                    cause = exc.__cause__
                    http_status = getattr(cause, "status_code", None) or getattr(getattr(cause, "response", None), "status_code", None)
                    if schema is None or http_status not in {400, 422}:
                        raise
                    finish_knowledge_model_request(agent, error=exc)
                    self.structured_selection_rejected = True
                    start_knowledge_model_request(agent, projected, tools)
                    message = await traced_chat(agent, phase, messages=projected, tools=tools)
                if phase == "knowledge":
                    finish_knowledge_model_request(agent, response=message)
                usage = getattr(agent.model_client, "last_usage", None)
                for field in ("input_tokens", "output_tokens", "total_tokens"):
                    set_attribute(llm_span, "llm." + field, getattr(usage, field, None))
            log_model_call_diagnostics(agent.model_client, phase=phase)
            status = "success"
        except BaseException as exc:
            if phase == "knowledge":
                finish_knowledge_model_request(agent, error=exc)
            raise
        finally:
            if callback is not None:
                await callback("model_finished", {"call_id": event_id, "phase": phase, "status": status})
            for assistant, call, result in self.rejections:
                agent._discard_rejected_tool_call(messages, assistant, call, result)
            self.rejections.clear()
        return self.admit_response(message, tools)

    def admit_response(self, message, tools):
        """Apply product batch reservation before executing native effects."""
        agent, phase, messages = self.agent, self.phase, self.messages
        evidence = getattr(agent, "_evidence_state", None) if phase in {"main", "sub"} else None
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise ValueError("Invalid assistant response")
        reserved = self.reserved_tool_call_ids | set(getattr(evidence, "tool_results", {}))
        _assign_tool_call_ids(message, messages, reserved_ids=reserved)
        messages.append(message)
        if evidence is not None:
            evidence.pending_error = None
        self.pending = message
        self.dispatched = False
        self.results = {}
        self.accepted = []
        calls = message.get("tool_calls") or []
        if not calls:
            if not str(message.get("content") or "").strip():
                self.empty_responses += 1
                if self.empty_responses >= 2:
                    if phase == "knowledge" and self.knowledge_state is not None:
                        raise PhaseFinished(self.fallback(None, "Repeatedly empty model response."))
                    raise PhaseFinished("(The model did not produce an answer.)")
                messages.append({"role": "user", "content": "You produced neither an answer nor a tool call. Return the required answer."})
            return message
        self.empty_responses = 0
        if phase == "knowledge" and self.selection_only:
            self.selection_only_rejections += 1
            if self.selection_only_rejections >= 2:
                raise PhaseFinished(self.fallback(None, "Repeated calls in selection-only mode."))
        self.last_attempt = phase == "knowledge"
        if phase == "sub" and (
            (self.state.tool_calls < SUB_RUN_SOFT_TOOL_LIMIT
             and self.state.tool_calls + len(calls) > SUB_RUN_SOFT_TOOL_LIMIT)
            or (self.state.tool_calls >= SUB_RUN_SOFT_TOOL_LIMIT
                and any(c.get("function", {}).get("name") != ADD_EVIDENCE_TOOL_NAME for c in calls))
        ):
            inherited = set(getattr(evidence, "_sub_run_inherited_ids", set()))
            raise PhaseFinished(json.dumps({
                "status": "partial", "summary": "The sub-run reached its soft tool budget.",
                "evidence_ids": [i for i in getattr(evidence, "evidences", {}) if i not in inherited][:16],
                "confidence": "low", "uncertainties": ["Further work requires a separate sub-run."],
            }, ensure_ascii=False))
        # Reserve the full model batch before any backend or approval runs.
        if self.state.tool_calls + len(calls) > self.max_tool_calls and self.request_limit is None:
            raise RuntimeError(f"Abbruch in Phase {phase!r} nach {self.max_tool_calls} Tool-Aufrufen.")
        permitted = {t["function"]["name"] for t in tools}
        remaining = (max(0, self.request_limit - getattr(agent, "_request_tool_calls", 0))
                     if self.request_limit is not None else len(calls))
        if self.request_limit is not None:
            agent._request_tool_calls = getattr(agent, "_request_tool_calls", 0) + min(len(calls), remaining)
        for index, call in enumerate(calls):
            name = call.get("function", {}).get("name")
            flow_allowed = getattr(agent, "_flow_tool_allowlist", None)
            flow_denied = flow_allowed is not None and name not in flow_allowed
            reason = None
            outcome = "blocked"
            if index >= remaining or name not in permitted or flow_denied or (phase == "knowledge" and index > 0):
                reason = ("Tool-call limit reached." if index >= remaining else
                          "Tool is not allowed by this Flow step." if flow_denied else
                          "Tool does not exist in this phase or is disabled by policy.")
            else:
                try:
                    parse_tool_arguments(call["function"].get("arguments"))
                except ValueError as exc:
                    reason = str(exc)
                    outcome = "invalid_arguments"
            if reason is not None:
                if self.request_limit is None:
                    self.state.tool_calls += 1
                record_security_event(agent, "tool_rejected", outcome)
                error = agent._append_tool_error(messages, call, name, reason)
                self.results[call["id"]] = deferred_tool_result(error, evidence) if phase in {"main", "sub"} else error["content"]
                self.rejections.append((message, call, error))
            else:
                self.accepted.append(call)
        return message

    async def execute(self, call_id, name):
        async with self.lock:
            # Require exact identity even for previously rejected/resolved
            # calls. A native caller cannot retrieve or execute another call
            # by presenting its ID with a different name.
            if not any(c["id"] == call_id and c["function"]["name"] == name
                       for c in (self.pending or {}).get("tool_calls", ())):
                raise ModelRetry("Tool was not authorized in this phase.")
            if call_id in self.results:
                return self.results[call_id]
            if not any(c["id"] == call_id and c["function"]["name"] == name for c in self.accepted):
                raise ModelRetry("Tool was not authorized in this phase.")
            if not self.dispatched:
                self.dispatched = True
                self.selection_only = await dispatch_batch(
                    self.agent, message=self.pending, messages=self.messages,
                    tool_calls=[c for c in self.accepted if c["function"]["name"] not in EVIDENCE_TOOL_NAMES], routes=self.routes,
                    enabled_server_names=self.enabled_server_names, max_tool_calls=self.max_tool_calls,
                    phase=self.phase, knowledge_state=self.knowledge_state,
                    max_concept_reads=self.max_concept_reads, state=self.state,
                    knowledge_selection_only_mode=self.selection_only,
                    transient_rejections=self.rejections,
                )
                # Session-bound SDK agents keep the worker lease as their
                # effect boundary. Execute evidence via the same capability,
                # never the generic backend dispatcher.
                if not self._native_evidence_active and self.hosted_evidence is not None:
                    from cli_agent.native.evidence import invoke_hosted_evidence
                    for call in self.accepted:
                        if call["function"]["name"] in EVIDENCE_TOOL_NAMES:
                            await invoke_hosted_evidence(self, call)
                for m in self.messages:
                    if m.get("role") == "tool" and m.get("tool_call_id"):
                        self.results[m["tool_call_id"]] = (
                            deferred_tool_result(m, getattr(self.agent, "_evidence_state", None))
                            if self.phase in {"main", "sub"}
                            else m.get("content", "")
                        )
            if call_id in self.results:
                return self.results[call_id]
            error = "Tool did not return a result."
            return ToolFailed(error) if self.phase in {"main", "sub"} else error

    async def resolve_deferred(self, ctx: RunContext, requests: DeferredToolRequests) -> DeferredToolResults:
        # All authorization, including arguments and per-call approval, remains
        # at the effect boundary. Match native IDs and names against the exact
        # batch captured from the provider, before any effect is attempted.
        from cli_agent.native.deferred import resolve_effect_batch
        expected = {c["id"]: c["function"]["name"] for c in self.accepted
                    if c["function"]["name"] not in self.native_evidence_names}
        rejected = {c["id"]: c["function"]["name"]
                    for c in (self.pending or {}).get("tool_calls", ())
                    if c["function"]["name"] not in self.native_evidence_names
                    and c["id"] in self.results and c["id"] not in expected}
        return await resolve_effect_batch(
            requests, accepted=expected, rejected=rejected, execute=self.execute,
        )

    def fallback(self, selection, reason):
        result = _fallback_knowledge_selection(selection, self.knowledge_state, reason=reason)
        self.agent._trace_diagnostic("knowledge_selection_fallback.json", result)
        return json.dumps(result, ensure_ascii=False)

    def validate(self, output):
        if self.phase != "knowledge" or self.knowledge_state is None:
            return output
        state = self.knowledge_state
        selection, error = _validate_knowledge_selection(output, state)
        if selection and selection.get("found_content") and not state.concepts:
            self.premature_selections += 1
            error = "Positive selection requires successfully read source concepts."
            if self.premature_selections > MAX_PREMATURE_KNOWLEDGE_RETRIES:
                return self.fallback(selection, error)
            self.messages.append({"role": "user", "content": "No valid source token exists yet. "
                                  "Read a source or return found_content:false with reason_code:not_applicable."})
            raise ModelRetry(error)
        if self.require_found and selection and not selection.get("found_content"):
            error = "A format-only repair must not discard the positive selection."
        if error:
            self.invalid_selections += 1
            if self.invalid_selections > MAX_KNOWLEDGE_SELECTION_RETRIES:
                return self.fallback(selection, error)
            if selection and selection.get("found_content"):
                self.require_found = True
            if state.concepts:
                self.selection_only = True
            tokens = {token: doc["path"] for token, doc in state.concepts.items()}
            self.messages.append({"role": "user", "content":
                f"Invalid final Knowledge selection: {error}. Use only issued tokens: {json.dumps(tokens)}."})
            raise ModelRetry(str(error))
        return json.dumps(selection, ensure_ascii=False)

    async def resolve_native(self, ctx, requests):
        """Shared native external-effect path for SDK overrides and exports."""
        if requests.approvals:
            raise RuntimeError("Foreign approval requests cannot be approved by cli-agent.")
        offered = self.get_tools()
        names = {t["function"]["name"] for t in offered}
        if any(c.tool_name not in names for c in requests.calls):
            raise RuntimeError("Unexpected external tool in SDK phase agent.")
        ids = [c.tool_call_id for c in requests.calls]
        message = {"role": "assistant", "content": "", "tool_calls": [
            {"id": c.tool_call_id, "type": "function", "function": {"name": c.tool_name, "arguments": copy.deepcopy(c.args)}}
            for c in requests.calls
        ]}
        self.admit_response(message, offered)
        if ids != [c["id"] for c in message["tool_calls"]]:
            raise RuntimeError("SDK phase agent reused a product tool call ID.")
        results = await self.resolve_deferred(ctx, requests)
        for assistant, call, result in self.rejections:
            self.agent._discard_rejected_tool_call(self.messages, assistant, call, result)
        self.rejections.clear()
        return results

    def native_tokens(self):
        if self.phase == "knowledge":
            return set(self.knowledge_state.concepts)
        if self.phase == "sub":
            evidence = getattr(self.agent, "_evidence_state", None)
            return set(getattr(evidence, "evidences", {})) - set(getattr(evidence, "_sub_run_inherited_ids", ()))
        return set()

    def validate_native(self, output):
        if self.phase == "knowledge":
            _, error = _validate_knowledge_selection(output.model_dump_json(), self.knowledge_state)
            if error:
                raise ModelRetry(error)
        elif self.phase == "sub":
            from cli_agent.state.sub_runs import validate_sub_result
            try:
                validate_sub_result(output.model_dump_json(), self.native_tokens())
            except ValueError as exc:
                raise ModelRetry(str(exc)) from exc
        return output

    async def run_override(self):
        from cli_agent.native.phase_agents import run_replacement
        from cli_agent.native.phase_contracts import KnowledgeDependencies, SubAgentDependencies
        deps = KnowledgeDependencies() if self.phase == "knowledge" else SubAgentDependencies() if self.phase == "sub" else None
        if deps is not None:
            tokens = deps.known_tokens if self.phase == "knowledge" else deps.new_evidence_ids
            tokens.update(self.native_tokens())

        async def resolve(ctx, requests):
            results = await self.resolve_native(ctx, requests)
            if deps is not None:
                tokens.update(self.native_tokens())
            return results

        visible = self.messages if self.phase in {"main", "sub"} else messages_for_model(self.messages)
        from pydantic_ai.capabilities import AbstractCapability
        runner = self

        class ValidateProductOutput(AbstractCapability):
            async def after_output_validate(self, ctx, *, output_context, output):
                return runner.validate_native(output)

        output = await run_replacement(
            self.agent, self.phase, visible, deps=deps,
            request_limit=max(3, self.max_tool_calls + 8), tool_limit=self.max_tool_calls,
            toolsets=[DeferredProductToolset(self)], trusted_tool_results=self.phase in {"main", "sub"},
            capabilities=[HandleDeferredToolCalls(resolve), ValidateProductOutput(),
                          *evidence_capabilities(self, override=True, deps=deps)],
        )
        if self.phase == "knowledge":
            # The product registry (not the supplied dependency object) is
            # authoritative. An unknown or malformed selection fails closed.
            output = self.validate(output)
        self.messages.append({"role": "assistant", "content": output})
        return output

    async def run(self):
        self.enable_native_evidence()
        from cli_agent.native.phase_agents import replacement
        if replacement(self.agent, self.phase) is not None:
            try:
                return await self.run_override()
            except PhaseFinished as exc:
                return str(exc)

        contract = getattr(self.agent, "_flow_output_contract", None) if self.phase == "main" else None
        retries = max(3, MAX_KNOWLEDGE_SELECTION_RETRIES + 1)
        if contract is not None:
            # Separate model-output retries from tool-argument retries. The
            # contract independently bounds syntax/schema and semantic errors.
            retries = {"tools": retries, "output": contract.retry_budget}
        native = AgentFactory(ProjectedModel(self)).create(
            instructions="", deps_type=object, toolsets=[DeferredProductToolset(self)],
            capabilities=[HandleDeferredToolCalls(self.resolve_deferred), *evidence_capabilities(self)],
            retries=retries,
            end_strategy="exhaustive", max_tool_concurrency=1,
        )
        if contract is None:
            native.output_validator(self.validate)
        else:
            @native.output_validator
            async def validate_flow_output(output: str) -> str:
                return await contract.validate(output, self.messages)
        try:
            result = await native.run(
                "Execute the authorized phase.",
                usage_limits=UsageLimits(request_limit=max(3, self.max_tool_calls + 8
                    + (contract.validation_retries if contract is not None else 0))),
            )
            return result.output
        except PhaseFinished as exc:
            return str(exc)
