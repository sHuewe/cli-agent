"""Slim Agent Factory and Run Context for the Pydantic AI foundation.

This module provides the minimal interface that later Sub-PRs will extend
to compose native agents while preserving cli-agent's public contracts
and security boundaries.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from pydantic_ai import Agent, RunContext as PydanticRunContext


@runtime_checkable
class RunContext(Protocol):
    """Minimal run context shared by native agents.

    Later steps will attach policy, session, workspace, and phase information.
    """

    session_id: str
    phase: str
    metadata: dict[str, Any]


@dataclass
class DefaultRunContext:
    """Concrete default implementation of RunContext for the foundation PoC."""

    session_id: str = "poc-session"
    phase: str = "main"
    metadata: dict[str, Any] = field(default_factory=dict)


class AgentFactory:
    """Factory that constructs native Pydantic AI agents.

    In this foundation step the factory is intentionally thin. Subsequent
    Sub-PRs will inject policy-aware toolsets, model providers, and
    phase-specific configuration.
    """

    def __init__(self, model: str | Any = "test") -> None:
        self._model = model

    def create(
        self,
        *,
        instructions: str = "You are a helpful assistant.",
        output_type: type | None = None,
        tools: list[Any] | None = None,
        deps_type: type = DefaultRunContext,
    ) -> Agent[Any, Any]:
        """Create a new Agent with the given configuration.

        Parameters
        ----------
        instructions:
            System / developer instructions for the agent.
        output_type:
            Optional structured output type (Pydantic model or plain type).
        tools:
            Optional list of already-registered tools or tool functions.
        deps_type:
            Type of the dependency / run context object.
        """
        agent: Agent[Any, Any] = Agent(
            self._model,
            instructions=instructions,
            output_type=output_type,
            deps_type=deps_type,
        )
        if tools:
            for tool in tools:
                # Support both raw functions and pre-built Tool objects
                if callable(tool):
                    agent.tool(tool)
                else:
                    agent.add_tool(tool)
        return agent


def create_poc_agent(
    model: Any = "test",
    *,
    with_tool: bool = True,
    output_type: type | None = None,
) -> Agent[DefaultRunContext, Any]:
    """Convenience constructor for the foundation proof-of-concept.

    Demonstrates structured output, a simple tool call, and streaming
    capability. Uses the TestModel by default so the PoC can run without
    external credentials.
    """
    from pydantic import BaseModel

    class PocResult(BaseModel):
        answer: str
        source: str = "poc"

    factory = AgentFactory(model=model)
    tools = [echo_tool] if with_tool else None
    return factory.create(
        instructions=(
            "You are a foundation PoC agent. "
            "Answer the user and, when appropriate, call the echo tool."
        ),
        output_type=output_type or PocResult,
        tools=tools,
        deps_type=DefaultRunContext,
    )


def echo_tool(ctx: PydanticRunContext[DefaultRunContext], message: str) -> str:
    """Echo the provided message back to the model.

    This tool is intentionally simple and side-effect free so it can be
    used in the foundation PoC and unit tests.
    """
    return f"echo:{message}"
