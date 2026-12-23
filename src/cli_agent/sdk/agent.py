"""Persistent notebook-friendly agent; owns one task for MCP async lifecycle."""
from __future__ import annotations

from cli_agent.models.image_input import ImageAttachment, normalize_images

import asyncio
import json
import inspect
import logging
import uuid
from time import monotonic
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from pydantic_ai import Agent as NativeAgent
    from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults, RunContext
    from .phases import (PlanningDependencies, PlanningOutput, KnowledgeDependencies, KnowledgeOutput, MainDependencies, ImageExtractionDependencies, EvidenceValidationDependencies, EvidenceValidationOutput, SubAgentDependencies, SubAgentOutput)

from cli_agent.platform.execution import OneShotRunOptions, prepare_agent
from cli_agent.platform.local_commands import classify_local_command
from cli_agent.settings.config import AppConfig
from cli_agent.settings.admin_config import AdminConfig
from cli_agent.runtime.knowledge_trace import KnowledgeTrace, KnowledgeTraceCollector
from .events import AgentEvent, ToolCallRecord
from .tool_trace import ToolArgumentCollector
from .usage import UsageSummary, summarize_usage, usage_history
from .tools import ToolInfo, available_tools
from .mcp import McpInterface, execute_direct_tool
from .python_tools import register_python_tools
from .context import add_reference_context
from .state import SessionState, session_state
from .artifacts import AgentArtifact, MAX_SDK_ARTIFACTS_PER_RUN, MAX_SDK_ARTIFACT_BYTES_PER_RUN


DeferredHandler = Callable[["RunContext", "DeferredToolRequests"], "DeferredToolResults | None"]


@dataclass(frozen=True)
class AgentResult:
    answer: str
    tool_calls: tuple[ToolCallRecord, ...] = ()
    events: tuple[AgentEvent, ...] = ()
    usage: UsageSummary | None = None
    session_usage: UsageSummary | None = None
    parsed: Any = None
    artifacts: tuple[AgentArtifact, ...] = ()
    knowledge_trace: KnowledgeTrace | None = None


class Agent:
    def __init__(
        self, *, project_config: AppConfig, admin_config: AdminConfig,
        project_path: Path | None, run_options: dict[str, Any],
        event_callback: Any = None, python_tools: tuple = (),
        knowledge_trace_include_content: bool | None = None,
        system_prompt_override: str | None = None,
        tool_trace_include_arguments: bool = False,
        tool_trace_redact_keys: tuple[str, ...] = (),
        phase_agents: dict[str, Any] | None = None,
    ) -> None:
        self._config = project_config
        self._policy = admin_config
        self._config_path = project_path
        self._options = dict(run_options)
        self._event_callback = event_callback
        self._python_tools = python_tools
        self._phase_agents = dict(phase_agents or {})
        self._knowledge_trace_include_content = knowledge_trace_include_content
        self._system_prompt_override = system_prompt_override
        self._tool_trace_include_arguments = tool_trace_include_arguments
        self._tool_trace_redact_keys = tool_trace_redact_keys
        self.mcp = McpInterface(self)
        self._event_queue: asyncio.Queue[AgentEvent | None] | None = None
        self._event_worker: asyncio.Task[None] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[tuple[str, Any, asyncio.Future[Any]] | None] | None = None
        self._usage_start = 0
        self._initial_servers: frozenset[str] = frozenset()
        self._initial_okf_enabled = False
        self._ready: asyncio.Future[None] | None = None
        self._closed = False
        # Identifies the only request currently executing on the MCP-owning
        # worker. Cancelling a queued request must never cancel another run.
        self._active_future: asyncio.Future[AgentResult] | None = None

    # ... (the rest of the class remains unchanged except the phase methods below)

    def _get_phase_agent(self, phase: str, *, detached: bool = False, deferred_handler: DeferredHandler | None = None):
        from .phases import configured_phase_agent
        if phase in self._phase_agents:
            return self._phase_agents[phase]
        return configured_phase_agent(
            phase, self._config, self._policy,
            workspace=Path(self._options.get("workspace", Path.cwd())),
            system_prompt_override=self._system_prompt_override,
            sdk=None if detached else self,
            deferred_handler=deferred_handler,
        )

    def get_planning_agent(self, *, detached: bool = False, deferred_handler: DeferredHandler | None = None) -> NativeAgent[PlanningDependencies, PlanningOutput]:
        """Create a native planning agent; detached=True omits session tools.

        deferred_handler: optional custom handler for DeferredToolRequests.
        When provided, a HandleDeferredToolCalls capability is registered with it
        (taking precedence over the session capability's default resolver).
        """
        return self._get_phase_agent("planning", detached=detached, deferred_handler=deferred_handler)

    def get_knowledge_agent(self, *, detached: bool = False, deferred_handler: DeferredHandler | None = None) -> NativeAgent[KnowledgeDependencies, KnowledgeOutput]:
        """Create a native knowledge agent; detached=True omits session tools."""
        return self._get_phase_agent("knowledge", detached=detached, deferred_handler=deferred_handler)

    def get_main_agent(self, *, detached: bool = False, deferred_handler: DeferredHandler | None = None) -> NativeAgent[MainDependencies, str]:
        """Create a native main agent; detached=True omits session tools."""
        return self._get_phase_agent("main", detached=detached, deferred_handler=deferred_handler)

    def get_image_extraction_agent(self, *, detached: bool = False, deferred_handler: DeferredHandler | None = None) -> NativeAgent[ImageExtractionDependencies, str]:
        """Create a native image_extraction agent; detached=True omits session tools."""
        return self._get_phase_agent("image_extraction", detached=detached, deferred_handler=deferred_handler)

    def get_evidence_validation_agent(self, *, detached: bool = False, deferred_handler: DeferredHandler | None = None) -> NativeAgent[EvidenceValidationDependencies, EvidenceValidationOutput]:
        """Create a native evidence_validation agent; detached=True omits session tools."""
        return self._get_phase_agent("evidence_validation", detached=detached, deferred_handler=deferred_handler)

    def get_sub_agent(self, *, detached: bool = False, deferred_handler: DeferredHandler | None = None) -> NativeAgent[SubAgentDependencies, SubAgentOutput]:
        """Create a native sub agent; detached=True omits session tools."""
        return self._get_phase_agent("sub", detached=detached, deferred_handler=deferred_handler)
