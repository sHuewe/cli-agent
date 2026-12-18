"""Native Pydantic AI foundation for cli-agent v1.2.0.

This package defines the slim Agent Factory and Run Context interfaces
that subsequent migration steps will build upon. Experimental code from
pydantic-ai-experimental is used only as a reference, not copied.

Sub-PR 03 adds native model providers with secure transport.
"""

from .factory import AgentFactory, DefaultRunContext, RunContext, create_poc_agent
from .models import create_native_model, create_native_vision_model, create_secure_http_client

__all__ = [
    "AgentFactory",
    "DefaultRunContext",
    "RunContext",
    "create_poc_agent",
    "create_native_model",
    "create_native_vision_model",
    "create_secure_http_client",
]
