"""Native Pydantic AI foundation for cli-agent v1.2.0.

This package defines the slim Agent Factory and Run Context interfaces
that subsequent migration steps will build upon. Experimental code from
pydantic-ai-experimental is used only as a reference, not copied.
"""

from .factory import AgentFactory, DefaultRunContext, RunContext, create_poc_agent

__all__ = ["AgentFactory", "DefaultRunContext", "RunContext", "create_poc_agent"]
