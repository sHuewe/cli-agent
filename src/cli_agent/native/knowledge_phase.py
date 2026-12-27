"""Knowledge-specific retrieval progress, selection contracts and diagnostics."""
from __future__ import annotations

import json

from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelRequest, UserPromptPart

from cli_agent.context.agent_knowledge import (
    _fallback_knowledge_selection, _validate_knowledge_selection,
    MAX_KNOWLEDGE_SELECTION_RETRIES, MAX_PREMATURE_KNOWLEDGE_RETRIES, KNOWLEDGE_SELECTION_SCHEMA,
)
from cli_agent.models.model import ModelRequestError
from cli_agent.native.model_io import request_model
from cli_agent.native.phase_contracts import KnowledgeDependencies
from cli_agent.native.provider import product_messages, product_response, product_tool_definition
from cli_agent.native.runtime import PhaseFinished, ProductPhase
from cli_agent.runtime.agent_prompts import KNOWLEDGE_FINALIZATION_GUIDANCE
from cli_agent.runtime.knowledge_diagnostics import start_knowledge_model_request, finish_knowledge_model_request


class KnowledgePhase(ProductPhase):
    phase = "knowledge"
    max_calls_per_response = 1
    graph_retries = max(3, MAX_KNOWLEDGE_SELECTION_RETRIES + 1)

    def __init__(self, agent, **kwargs):
        super().__init__(agent, **kwargs)
        self.invalid_selections = 0
        self.premature_selections = 0
        self.require_found = False
        self.last_progress = getattr(self.knowledge_state, "successful_followup_calls", 0)
        self.stalled_rounds = 0
        self.last_attempt = False
        self.selection_only_rejections = 0
        self.structured_selection_rejected = False

    def phase_tools(self):
        k = self.knowledge_state
        if k is not None:
            if self.state.tool_calls >= self.max_tool_calls or k.chroma_budget_exhausted:
                self.selection_only = True
                k.retrieval_limited = True
                k.limit_reason = "context_budget" if k.chroma_budget_exhausted else "tool_budget"
            if self.selection_only:
                return []
        return super().phase_tools()

    def check_retrieval_progress(self):
        """Switch to selection-only when repeated admitted calls make no progress."""
        k = self.knowledge_state
        if k is None:
            return False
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
                self.messages.append({"role": "user", "content": "Repeated Knowledge calls made no progress. "
                                      "Select only existing source tokens. " + KNOWLEDGE_FINALIZATION_GUIDANCE})
                # Native tools may have already been prepared for this turn.
                return True
        if self.selection_only and not k.concepts:
            raise PhaseFinished(self.fallback(None, "Knowledge budget exhausted before reading a source."))
        return False

    async def prepare_request(self, tools, projected):
        if self.check_retrieval_progress():
            tools = []
        tools, projected = await super().prepare_request(tools, projected)
        k = self.knowledge_state
        if k is not None and k.use_navigation_refs and k.rejected_navigation and not self.selection_only:
            projected = [*projected, ModelRequest(parts=[UserPromptPart(
                "Host navigation recovery state: " + json.dumps({
                    "recent_failed_calls": k.rejected_navigation, "unvisited": k.remaining_navigation(),
                }, ensure_ascii=False))])]
        return tools, projected

    def selection_schema(self):
        k = self.knowledge_state
        if (self.selection_only and k is not None and k.use_navigation_refs
                and getattr(getattr(self.agent, "_okf_options", None), "structured_selection", False)
                and getattr(self.agent.model_client, "supports_structured_output", False)
                and not self.structured_selection_rejected):
            return KNOWLEDGE_SELECTION_SCHEMA
        return None

    async def exchange(self, projected, tools):
        agent = self.agent
        schema = self.selection_schema()
        tool_view = [product_tool_definition(t) for t in tools]

        def start(schema=None):
            start_knowledge_model_request(agent, product_messages(projected), tool_view,
                                          **({"response_schema": schema} if schema else {}))

        try:
            start(schema)
            try:
                response = await request_model(agent, self.phase, projected, tools, response_schema=schema)
            except ModelRequestError as exc:
                cause = exc.__cause__
                http_status = getattr(cause, "status_code", None) or getattr(getattr(cause, "response", None), "status_code", None)
                if schema is None or http_status not in {400, 422}:
                    raise
                finish_knowledge_model_request(agent, error=exc)
                self.structured_selection_rejected = True
                start()
                response = await request_model(agent, self.phase, projected, tools)
            message = product_response(response)
            finish_knowledge_model_request(agent, response=message)
            return response, message
        except BaseException as exc:
            finish_knowledge_model_request(agent, error=exc)
            raise

    def before_tool_batch(self, calls):
        if self.selection_only:
            self.selection_only_rejections += 1
            if self.selection_only_rejections >= 2:
                raise PhaseFinished(self.fallback(None, "Repeated calls in selection-only mode."))
        self.last_attempt = True

    def finish_empty(self):
        if self.knowledge_state is not None:
            raise PhaseFinished(self.fallback(None, "Repeatedly empty model response."))
        super().finish_empty()

    def fallback(self, selection, reason):
        result = _fallback_knowledge_selection(selection, self.knowledge_state, reason=reason)
        self.agent._trace_diagnostic("knowledge_selection_fallback.json", result)
        return json.dumps(result, ensure_ascii=False)

    def validate(self, output):
        state = self.knowledge_state
        if state is None:
            return output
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

    def native_tokens(self):
        return set(self.knowledge_state.concepts)

    def native_dependencies(self):
        deps = KnowledgeDependencies()
        return deps, deps.known_tokens

    def validate_native(self, output):
        _, error = _validate_knowledge_selection(output.model_dump_json(), self.knowledge_state)
        if error:
            raise ModelRetry(error)
        return output

    def finalize_override(self, output):
        # The product registry remains authoritative even for an SDK override.
        return self.validate(output)
