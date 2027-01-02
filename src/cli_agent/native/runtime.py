"""Common product phase lifecycle and effect boundary for native agents.

Phase-specific prompt, retrieval and output selection live in concrete
phase classes. The product owns trusted admission, approvals and the canonical
transcript; Pydantic AI owns the request / tool / output graph.
"""
from __future__ import annotations

import uuid

from pydantic_ai import RunContext, DeferredToolRequests, DeferredToolResults, ToolFailed
from pydantic_ai.capabilities import HandleDeferredToolCalls
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.tools import ToolDefinition

from cli_agent.native.phase_graph import run_managed_graph
from cli_agent.native.phase_output import output_instructions, route_output
from cli_agent.native.provider import native_messages, product_response
from cli_agent.native.model_io import request_model, admitted_graph_response
from cli_agent.native.toolsets import PolicyToolset
from cli_agent.native.deferred import resolve_effect_batch
from cli_agent.runtime.product_phase import _assign_tool_call_ids, dispatch_batch
from cli_agent.evidence.capability import EVIDENCE_TOOL_NAMES
from cli_agent.native.evidence import evidence_capabilities
from cli_agent.native.tool_results import deferred_tool_result
from cli_agent.state.message_visibility import messages_for_model
from cli_agent.platform.telemetry import span, set_attribute
from cli_agent.models.model import log_model_call_diagnostics
from cli_agent.security.audit import record_security_event
from cli_agent.security.tool_arguments import parse_tool_arguments


class PhaseFinished(Exception):
    """Product-specific early finalization, not a second model loop."""


class ProductPhase:
    """Common native phase lifecycle and product effect admission."""

    phase: str
    trusted_tool_results = False
    graph_retries = 3
    max_calls_per_response: int | None = None

    def __init__(self, agent, *, messages, tools, routes, enabled_server_names,
                 max_tool_calls, knowledge_state,
                 state, reserved_tool_call_ids=None):
        self.agent = agent
        self.messages = messages
        self.tools = tools
        self.routes = routes
        self.enabled_server_names = enabled_server_names
        self.max_tool_calls = max_tool_calls
        self.knowledge_state = knowledge_state
        self.state = state
        self.reserved_tool_call_ids = set(reserved_tool_call_ids or ())
        self.offered_names: set[str] = set()
        self.pending = None
        self.accepted = []
        self.results = {}
        self.external_resolved = False
        self.rejections = []
        self.request_limit = None
        self.empty_responses = 0
        self.native_evidence_names = frozenset()
        self._native_evidence_active = False
        self.hosted_evidence = None
        self.allow_plan_completion = True

    def prepare_managed_graph(self):
        """Settle options that only apply to the host-owned native graph."""

    def internal_tool_handlers(self):
        """Phase-local product controls, never supplied by an external backend."""
        return {}

    def phase_tools(self):
        """Phase-specific candidate catalog, prior to shared Flow restrictions."""
        return list(self.tools)

    def get_tools(self):
        offered = self.phase_tools()
        permitted = getattr(self.agent, "_flow_tool_allowlist", None)
        if permitted is not None:
            offered = [t for t in offered if t["function"]["name"] in permitted]
        enabled = getattr(self.agent, "_tool_is_enabled", None)
        if enabled is not None:
            offered = [t for t in offered if t["function"]["name"] not in EVIDENCE_TOOL_NAMES
                       or enabled(t["function"]["name"])]
        return offered

    async def prepare_model_input(self):
        """Settle phase-local prompt changes before projection."""

    def observe_tools(self, tools: list[ToolDefinition]):
        """Publish the actual model-facing catalog to phase diagnostics."""

    async def prepare_request(self, tools, projected, output_tools=(), text_output=None):
        if projected is None:
            await self.prepare_model_input()
            projected = native_messages(self.messages)
        self.observe_tools([*tools, *output_tools])
        return tools, output_instructions(projected, output_tools, text_output)

    async def exchange(self, projected, tools, output_tools=(), text_output=None):
        response = await request_model(self.agent, self.phase, projected, tools, output_tools=output_tools,
                                       text_output=text_output)
        return response, product_response(response)

    def enable_native_evidence(self):
        if self.trusted_tool_results and getattr(self.agent, "_evidence_state", None) is not None:
            self.native_evidence_names = EVIDENCE_TOOL_NAMES
            self._native_evidence_active = True

    async def request(self, tools: list[ToolDefinition], *, projected: list[ModelMessage] | None = None,
                      output_tools=(), text_output=None) -> ModelResponse:
        agent, phase = self.agent, self.phase
        tools, projected = await self.prepare_request(tools, projected, output_tools, text_output)
        callback = getattr(agent, "event_callback", None) if getattr(agent, "_sdk_event_reporting", False) else None
        event_id = "model_" + uuid.uuid4().hex
        if callback is not None:
            await callback("model_started", {"call_id": event_id, "phase": phase})
        status = "error"
        try:
            with span("llm.request", phase=phase, model=getattr(agent.model_client, "model", "unknown")) as llm_span:
                response, message = await self.exchange(projected, tools, output_tools, text_output)
                usage = getattr(agent.model_client, "last_usage", None)
                for field in ("input_tokens", "output_tokens", "total_tokens"):
                    set_attribute(llm_span, "llm." + field, getattr(usage, field, None))
            log_model_call_diagnostics(agent.model_client, phase=phase)
            status = "success"
        finally:
            if callback is not None:
                await callback("model_finished", {"call_id": event_id, "phase": phase, "status": status})
            self.clear_rejections()
        output = route_output(self, response, message, output_tools, text_output)
        if output is not None:
            self.empty_responses = 0
            self.pending = None
            self.accepted = []
            self.results = {}
            self.external_resolved = True
            return output
        admitted = self.admit_response(message, {t.name for t in tools}, structured_output=bool(output_tools) or text_output is not None)
        return admitted_graph_response(response, admitted)

    def clear_rejections(self):
        for assistant, call, result in self.rejections:
            self.agent._discard_rejected_tool_call(self.messages, assistant, call, result)
        self.rejections.clear()

    def finish_empty(self):
        raise PhaseFinished("(The model did not produce an answer.)")

    def before_tool_batch(self, calls):
        """Apply phase-specific termination rules before any effect is admitted."""

    def admit_response(self, message: dict, permitted: set[str], *, structured_output=False) -> dict:
        """Apply product batch reservation before executing native effects."""
        agent, phase, messages = self.agent, self.phase, self.messages
        evidence = getattr(agent, "_evidence_state", None) if self.trusted_tool_results else None
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise ValueError("Invalid assistant response")
        reserved = self.reserved_tool_call_ids | set(getattr(evidence, "tool_results", {}))
        _assign_tool_call_ids(message, messages, reserved_ids=reserved)
        messages.append(message)
        self.pending = message
        self.external_resolved = False
        self.results = {}
        self.accepted = []
        calls = message.get("tool_calls") or []
        if not calls:
            if not str(message.get("content") or "").strip():
                self.empty_responses += 1
                if self.empty_responses >= 2:
                    self.finish_empty()
                # Structured graphs add their own output retry feedback via
                # PhaseOutputFeedback. Do not mix it with text-only repairs.
                if not structured_output:
                    messages.append({"role": "user", "content": "You produced neither an answer nor a tool call. Return the required answer."})
            else:
                self.empty_responses = 0
            return message
        self.empty_responses = 0
        self.before_tool_batch(calls)
        # Reserve the full model batch before any backend or approval runs.
        if self.state.tool_calls + len(calls) > self.max_tool_calls and self.request_limit is None:
            raise RuntimeError(f"Abbruch in Phase {phase!r} nach {self.max_tool_calls} Tool-Aufrufen.")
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
            if index >= remaining or name not in permitted or flow_denied or (self.max_calls_per_response is not None and index >= self.max_calls_per_response):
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
                self.results[call["id"]] = deferred_tool_result(error, evidence) if self.trusted_tool_results else error["content"]
                self.rejections.append((message, call, error))
            else:
                self.accepted.append(call)
        return message

    async def _dispatch_external(self):
        """One external dispatch per admitted response, including SDK leases.

        Native evidence is executed by its own capability. Collect only returns
        appended for this batch; prior transcript entries cannot satisfy it.
        """
        if self.external_resolved:
            raise RuntimeError("The authorized effect batch was already resolved.")
        self.external_resolved = True
        external = [c for c in self.accepted if c["function"]["name"] not in EVIDENCE_TOOL_NAMES]
        start = len(self.messages)
        if external:
            await dispatch_batch(
                self.agent, message=self.pending, messages=self.messages,
                tool_calls=external, routes=self.routes,
                enabled_server_names=self.enabled_server_names, max_tool_calls=self.max_tool_calls,
                phase=self.phase, knowledge_state=self.knowledge_state,
                state=self.state,

                transient_rejections=self.rejections,
                allow_plan_completion=self.allow_plan_completion,
                internal_handlers=self.internal_tool_handlers(),
            )
        # Session-bound SDK agents keep the worker lease as their effect
        # boundary. Invoke the same evidence capability behind that lease.
        if not self._native_evidence_active and self.hosted_evidence is not None:
            from cli_agent.native.evidence import invoke_hosted_evidence
            for call in self.accepted:
                if call["function"]["name"] in EVIDENCE_TOOL_NAMES:
                    await invoke_hosted_evidence(self, call)
        expected = {c["id"] for c in self.accepted
                    if c["function"]["name"] not in self.native_evidence_names}
        for m in self.messages[start:]:
            call_id = m.get("tool_call_id")
            if m.get("role") == "tool" and call_id in expected:
                self.results[call_id] = (
                    deferred_tool_result(m, getattr(self.agent, "_evidence_state", None))
                    if self.trusted_tool_results else m.get("content", "")
                )
        for call_id in expected:
            error = "Tool did not return a result."
            self.results.setdefault(call_id, ToolFailed(error) if self.trusted_tool_results else error)
        return self.results

    async def resolve_deferred(self, ctx: RunContext, requests: DeferredToolRequests) -> DeferredToolResults:
        # Validate the exact native envelope before performing *any* effect.
        expected = {c["id"]: c["function"]["name"] for c in self.accepted
                    if c["function"]["name"] not in self.native_evidence_names}
        rejected = {c["id"]: c["function"]["name"]
                    for c in (self.pending or {}).get("tool_calls", ())
                    if c["function"]["name"] not in self.native_evidence_names
                    and c["id"] in self.results and c["id"] not in expected}
        return await resolve_effect_batch(
            requests, accepted=expected, rejected=rejected, dispatch=self._dispatch_external,
        )

    def validate(self, output):
        return output

    async def resolve_native(self, ctx, requests):
        """Shared native external-effect path for SDK overrides and exports."""
        if requests.approvals:
            raise RuntimeError("Foreign approval requests cannot be approved by cli-agent.")
        offered = self.get_tools()
        names = {t["function"]["name"] for t in offered}
        if any(c.tool_name not in names for c in requests.calls):
            raise RuntimeError("Unexpected external tool in SDK phase agent.")
        ids = [c.tool_call_id for c in requests.calls]
        message = product_response(ModelResponse(parts=requests.calls))
        self.admit_response(message, names)
        if ids != [c["id"] for c in message.get("tool_calls", [])]:
            raise RuntimeError("SDK phase agent reused a product tool call ID.")
        results = await self.resolve_deferred(ctx, requests)
        self.clear_rejections()
        return results

    def native_tokens(self):
        return set()

    def native_dependencies(self):
        """Return the SDK dependency object and optional tracked host token set."""
        return None, None

    def validate_native(self, output):
        return output

    def finalize_override(self, output):
        return output

    def flow_contract(self):
        return None

    async def session_instructions(self):
        return self.messages[0]["content"]

    def validate_exported(self, output):
        return self.validate_native(output)

    async def run_override(self):
        from cli_agent.native.phase_agents import run_replacement
        deps, tokens = self.native_dependencies()
        if tokens is not None:
            tokens.update(self.native_tokens())

        async def resolve(ctx, requests):
            results = await self.resolve_native(ctx, requests)
            if tokens is not None:
                tokens.update(self.native_tokens())
            return results

        visible = self.messages if self.trusted_tool_results else messages_for_model(self.messages)
        from pydantic_ai.capabilities import AbstractCapability
        runner = self

        class ValidateProductOutput(AbstractCapability):
            async def after_output_validate(self, ctx, *, output_context, output):
                return runner.validate_native(output)

        output = await run_replacement(
            self.agent, self.phase, visible, deps=deps,
            request_limit=max(3, self.max_tool_calls + 8), tool_limit=self.max_tool_calls,
            toolsets=[PolicyToolset(self)], trusted_tool_results=self.trusted_tool_results,
            capabilities=[HandleDeferredToolCalls(resolve), ValidateProductOutput(),
                          *evidence_capabilities(self, override=True, deps=deps)],
        )
        output = self.finalize_override(output)
        self.messages.append({"role": "assistant", "content": output})
        return output

    async def run(self):
        self.enable_native_evidence()
        from cli_agent.native.phase_agents import replacement
        try:
            if replacement(self.agent, self.phase) is not None:
                return await self.run_override()

            contract = self.flow_contract()
            retries = self.graph_retries
            validate = self.validate
            if contract is not None:
                # Tool and structured flow output retries remain independent.
                retries = {"tools": retries, "output": contract.retry_budget}

                async def validate(output: str) -> str:
                    return await contract.validate(output, self.messages)

            self.prepare_managed_graph()
            return await run_managed_graph(
                self, prompt="Execute the authorized phase.",
                request_limit=max(3, self.max_tool_calls + 8
                    + (contract.validation_retries if contract is not None else 0)),
                retries=retries, validate=validate, capabilities=evidence_capabilities(self),
            )
        except PhaseFinished as exc:
            return str(exc)


def create_product_phase(agent, *, phase: str, **kwargs) -> ProductPhase:
    """Select an explicit product phase; no generic unknown-phase fallback."""
    from cli_agent.native.conversation_phase import MainPhase, SubPhase
    from cli_agent.native.generic_knowledge_phase import GenericKnowledgePhase
    from cli_agent.runtime.generic_knowledge import SourceRegistry

    if phase == "knowledge" and not isinstance(kwargs.get("knowledge_state"), SourceRegistry):
        raise ValueError("Knowledge requires a host-owned source registry.")
    phases = {"main": MainPhase, "sub": SubPhase, "knowledge": GenericKnowledgePhase}
    try:
        cls = phases[phase]
    except KeyError:
        raise ValueError(f"Unknown product phase: {phase!r}") from None
    return cls(agent, **kwargs)
