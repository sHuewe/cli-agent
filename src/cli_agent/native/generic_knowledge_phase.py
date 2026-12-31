"""Native Knowledge phase using only a named, live tool catalog."""
from __future__ import annotations

import json

from pydantic_ai import ModelRetry

from cli_agent.native.model_io import request_model
from cli_agent.native.phase_contracts import KnowledgeDependencies
from cli_agent.native.provider import product_messages, product_response, product_tool_definition
from cli_agent.native.runtime import ProductPhase
from cli_agent.runtime.generic_knowledge import knowledge_catalog
from cli_agent.runtime.knowledge_diagnostics import start_knowledge_model_request, finish_knowledge_model_request


class GenericKnowledgePhase(ProductPhase):
    phase = "knowledge"

    def phase_tools(self):
        if self.state.tool_calls >= self.max_tool_calls:
            self.knowledge_state.limited = True
        if self.knowledge_state.limited:
            return []
        live, routes = knowledge_catalog(self.agent)
        return [t for t in live if routes.get(t["function"]["name"]) is self.routes.get(t["function"]["name"])]

    async def exchange(self, projected, tools, output_tools=(), text_output=None):
        start_knowledge_model_request(self.agent, product_messages(projected),
                                      [product_tool_definition(t) for t in [*tools, *output_tools]])
        try:
            response = await request_model(self.agent, self.phase, projected, tools, output_tools=output_tools,
                                           text_output=text_output)
            message = product_response(response)
            finish_knowledge_model_request(self.agent, response=message)
            return response, message
        except BaseException as exc:
            finish_knowledge_model_request(self.agent, error=exc)
            raise

    def validate(self, output):
        try:
            return self.knowledge_state.select(output).model_dump_json()
        except (ValueError, TypeError) as exc:
            refs = list(self.knowledge_state.sources)
            message = "Return the required selection JSON using only these issued source_refs: " + json.dumps(refs)
            self.messages.append({"role": "user", "content": message})
            raise ModelRetry(message) from exc

    def native_tokens(self):
        return set(self.knowledge_state.sources)

    def native_dependencies(self):
        deps = KnowledgeDependencies()
        return deps, deps.known_source_refs

    def validate_native(self, output):
        try:
            return self.knowledge_state.select(output)
        except (ValueError, TypeError) as exc:
            refs = list(self.knowledge_state.sources)
            raise ModelRetry("Return the required selection using only these issued source_refs: "
                             + json.dumps(refs)) from exc

    def finalize_override(self, output):
        return self.validate(output)
