"""One factory for the product's native agent graphs."""
from __future__ import annotations

from typing import Any

from pydantic_ai import Agent


class AgentFactory:
    def __init__(self, model: Any) -> None:
        self._model = model

    def create(
        self,
        *,
        instructions: str = "",
        output_type: Any = str,
        tools: list[Any] | None = None,
        deps_type: type = object,
        toolsets: list[Any] | None = None,
        retries: int | dict[str, int] | None = None,
        capabilities: list[Any] | None = None,
        end_strategy: Any = "graceful",
        max_tool_concurrency: int | None = None,
    ) -> Agent[Any, Any]:
        agent = Agent(
            self._model,
            instructions=instructions,
            output_type=output_type,
            deps_type=deps_type,
            tools=tools or (),
            toolsets=toolsets,
            capabilities=capabilities,
            retries=retries,
            end_strategy=end_strategy,
            max_tool_concurrency=max_tool_concurrency,
        )
        # Logging/telemetry is explicitly policy-gated by cli-agent.
        agent.instrument = False
        return agent
