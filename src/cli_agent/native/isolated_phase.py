"""Ephemeral tool-free native graph for image and evidence preparation.

The product's canonical message format and source registry remain authoritative.
A single native request carries typed BinaryContent, never a URL or workspace
path; this run's messages are discarded rather than attached to the main agent.
"""
from __future__ import annotations


from pydantic_ai.messages import BinaryContent, ModelRequest, ModelResponse, SystemPromptPart, TextPart, UserPromptPart
from pydantic_ai.models import Model
from pydantic_ai.usage import UsageLimits

from cli_agent.models.image_input import ImageAttachment
from cli_agent.native.factory import AgentFactory
from cli_agent.native.provider import native_messages
from cli_agent.runtime.debug_trace import traced_chat


class IsolatedPhaseModel(Model):
    """Reuse the guarded provider and injected ModelClient for one native request."""

    def __init__(self, agent, phase, client):
        super().__init__()
        self.agent, self.phase, self.client = agent, phase, client

    @property
    def model_name(self):
        return str(getattr(self.client, "model", "cli-agent"))

    @property
    def system(self):
        return "cli-agent"

    async def request(self, messages, model_settings, model_request_parameters):
        if model_request_parameters.function_tools or model_request_parameters.output_tools:
            raise RuntimeError("Isolated phases must never have tools.")
        request = []
        for message in messages:
            if not isinstance(message, ModelRequest):
                raise ValueError("Isolated phases cannot continue a prior model run.")
            for part in message.parts:
                if isinstance(part, SystemPromptPart):
                    request.append({"role": "system", "content": part.content})
                elif isinstance(part, UserPromptPart):
                    content = [part.content] if isinstance(part.content, str) else part.content
                    texts, images = [], []
                    for item in content:
                        if isinstance(item, str):
                            texts.append(item)
                        elif isinstance(item, BinaryContent):
                            images.append(ImageAttachment(item.media_type, item.data).to_message_part())
                        else:
                            raise ValueError("Unsupported isolated-phase input.")
                    entry = {"role": "user", "content": "\n".join(texts)}
                    if images:
                        entry["images"] = images
                    request.append(entry)
                else:
                    raise ValueError("Unexpected isolated-phase message part.")
        response = await traced_chat(self.agent, self.phase, client=self.client, messages=request, tools=[])
        if (not isinstance(response, dict) or response.get("tool_calls")
                or not isinstance(response.get("content"), str) or not response["content"].strip()):
            raise ValueError("Invalid tool-free phase response.")
        return ModelResponse(parts=[TextPart(response["content"])], model_name=self.model_name)


async def run_isolated_phase(agent, phase, *, client, messages):
    # The canonical conversion validates image data and builds BinaryContent;
    # pass it directly as native history with no synthetic user request.
    from cli_agent.native.phase_agents import replacement, run_replacement
    if replacement(agent, phase) is not None:
        output = await run_replacement(agent, phase, messages, request_limit=1, tool_limit=0)
        return {"role": "assistant", "content": output}
    native = AgentFactory(IsolatedPhaseModel(agent, phase, client)).create(
        instructions="", retries=0,
    )
    result = await native.run(message_history=native_messages(messages), usage_limits=UsageLimits(request_limit=1))
    return {"role": "assistant", "content": result.output}
