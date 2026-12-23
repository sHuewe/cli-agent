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

    async def _consume_events(self) -> None:
        if not (self._event_queue is not None):
            raise AssertionError("Runtime invariant failed: self._event_queue is not None")
        while True:
            event = await self._event_queue.get()
            if event is None:
                return
            try:
                callback = self._event_callback
                if inspect.iscoroutinefunction(callback):
                    await callback(event)
                else:
                    # A synchronous presenter may block on console I/O or
                    # telemetry. Run it outside the MCP-owning event loop.
                    # Await each callback to preserve event delivery order.
                    value = await asyncio.to_thread(callback, event)
                    if inspect.isawaitable(value):
                        await value
            except Exception:
                logging.getLogger(__name__).exception("SDK event callback failed")

    async def _run_with_events(self, runtime: Any, prompt: str, images: tuple[ImageAttachment, ...] = ()) -> AgentResult:
        run_id = uuid.uuid4().hex
        events: list[AgentEvent] = []
        starts: dict[str, float] = {}
        open_tools: dict[str, str] = {}
        calls: list[ToolCallRecord] = []
        argument_collector = (
            ToolArgumentCollector(extra_redact_keys=self._tool_trace_redact_keys)
            if self._tool_trace_include_arguments else None
        )
        published: list[AgentArtifact] = []
        published_bytes = 0

        async def emit(kind: str, payload: dict[str, Any]) -> None:
            # Never expose raw MCP results, tool arguments or model payloads.
            call_id = str(payload.get("call_id") or "") or None
            duration_ms = None
            if call_id is not None:
                if kind in {"tool_started", "model_started", "sub_run_started", "phase_agent_started"}:
                    starts[call_id] = monotonic()
                if kind in {"tool_finished", "model_finished", "sub_run_finished", "phase_agent_finished"}:
                    started = starts.pop(call_id, None)
                    if started is not None:
                        duration_ms = (monotonic() - started) * 1000
            event = AgentEvent(
                type=kind, run_id=run_id, tool=payload.get("tool"),
                call_id=call_id, status=payload.get("status"),
                phase=payload.get("phase"), duration_ms=duration_ms,
            )
            nonlocal published_bytes
            if kind == "artifact_published":
                if len(published) >= MAX_SDK_ARTIFACTS_PER_RUN:
                    raise ValueError("SDK artifact count limit exceeded")
                store = getattr(runtime, "_result_artifacts", None)
                if store is None:
                    raise RuntimeError("No registered artifact store")
                data = store.read_registered(payload["path"])
                if published_bytes + len(data) > MAX_SDK_ARTIFACT_BYTES_PER_RUN:
                    raise ValueError("SDK artifact byte limit exceeded")
                published_bytes += len(data)
                published.append(AgentArtifact(
                    name=payload["filename"], mime_type=payload["mime_type"],
                    _content=data,
                ))
            if len(events) < 8192:
                events.append(event)
            if kind == "tool_started" and call_id:
                open_tools[call_id] = event.tool or ""
            elif kind == "tool_finished" and call_id:
                args, truncated = (
                    argument_collector.pop(call_id)
                    if argument_collector is not None else (None, False)
                )
                calls.append(ToolCallRecord(
                    name=open_tools.pop(call_id, event.tool or ""), call_id=call_id,
                    status=event.status or "finished", duration_ms=duration_ms,
                    input_parameters=args, arguments_truncated=truncated,
                ))
            if self._event_queue is not None and self._event_callback is not None:
                try:
                    self._event_queue.put_nowait(event)
                except asyncio.QueueFull:
                    pass
            # The runtime reports a delegated run through the ordinary
            # agent__start_sub_run tool lifecycle. Present a dedicated,
            # correlated event as well, without adding another ToolCallRecord.
            if event.tool == "agent__start_sub_run" and kind in {"tool_started", "tool_finished"}:
                delegated = AgentEvent(
                    type="sub_run_started" if kind == "tool_started" else "sub_run_finished",
                    run_id=run_id, tool=event.tool, call_id=call_id,
                    status=event.status, duration_ms=duration_ms,
                )
                if len(events) < 8192:
                    events.append(delegated)
                if self._event_queue is not None and self._event_callback is not None:
                    try:
                        self._event_queue.put_nowait(delegated)
                    except asyncio.QueueFull:
                        pass

        client = getattr(runtime, "model_client", None)
        before = len(usage_history(client))
        old_callback = getattr(runtime, "event_callback", None)
        prior_recorder = getattr(runtime, "_sdk_tool_argument_recorder", None)
        runtime.event_callback = emit
        runtime._sdk_event_reporting = True
        if argument_collector is not None:
            # Separate callback restricted to SDK-invoked runtime. Never emit
            # raw parameters via AgentEvent or frontend notifications.
            runtime._sdk_tool_argument_recorder = argument_collector.record
        collector = (
            KnowledgeTraceCollector(include_content=self._knowledge_trace_include_content)
            if self._knowledge_trace_include_content is not None else None
        )
        if collector is not None:
            runtime._sdk_knowledge_trace_collector = collector
        await emit("run_started", {})
        status = "success"
        try:
            answer = await runtime.ask(prompt, images=images) if images else await runtime.ask(prompt)
        except BaseException:
            status = "error"
            raise
        finally:
            await emit("run_finished", {"status": status})
            runtime.event_callback = old_callback
            runtime._sdk_event_reporting = False
            runtime._sdk_tool_argument_recorder = prior_recorder
            if collector is not None:
                runtime._sdk_knowledge_trace_collector = None
        for call_id, name in open_tools.items():
            args, truncated = (
                argument_collector.pop(call_id)
                if argument_collector is not None else (None, False)
            )
            calls.append(ToolCallRecord(
                name=name, call_id=call_id, status="interrupted",
                input_parameters=args, arguments_truncated=truncated,
            ))
        history = usage_history(client)
        parsed = None
        # The runtime handles commands locally and returns human-readable
        # status (or syntax feedback), even in JSON response mode. Keep the
        # same conservative classifier as the runtime: prose must still be
        # validated as a structured model response.
        local_command = classify_local_command(prompt)
        if (
            getattr(runtime, "response_format", "text") == "json"
            and not local_command.is_local
        ):
            def reject_constant(value: str) -> None:
                raise ValueError(f"Invalid JSON constant: {value}")
            parsed = json.loads(answer, parse_constant=reject_constant)
        return AgentResult(
            answer=answer, tool_calls=tuple(calls), events=tuple(events),
            parsed=parsed, artifacts=tuple(published),
            usage=summarize_usage(history[before:]),
            session_usage=summarize_usage(history[self._usage_start:]),
            knowledge_trace=collector.snapshot() if collector is not None else None,
        )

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
        """Create a native planning agent; detached=True omits session tools."""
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

    async def start(self) -> None:
        if self._closed:
            raise RuntimeError("Agent wurde bereits geschlossen.")
        if self._worker_task is not None:
            raise RuntimeError("Agent is already running.")
        loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        self._ready = loop.create_future()
        if self._event_callback is not None:
            self._event_queue = asyncio.Queue(maxsize=1024)
            self._event_worker = loop.create_task(self._consume_events())
        self._worker_task = loop.create_task(self._worker())
        try:
            await self._ready
        except asyncio.CancelledError:
            # A cancelled notebook cell / wait_for timeout must interrupt
            # initialization itself, not just the Future awaiting it.
            # The MCP transport stack is cleaned up on its owning worker task.
            if self._worker_task is not None and not self._worker_task.done():
                self._worker_task.cancel()
            await self.close()
            raise
        except BaseException:
            await self.close()
            raise

    async def _worker(self) -> None:
        if not (self._ready is not None and self._queue is not None):
            raise AssertionError("Runtime invariant failed: self._ready is not None and self._queue is not None")
        try:
            opts = OneShotRunOptions(
                workspace=Path(self._options.get("workspace", Path.cwd())),
                prompt="SDK initialization",
                config_file=self._config_path,
                **{k: v for k, v in self._options.items() if k != "workspace"},
            )
            prepared = prepare_agent(
                opts, project_config=self._config, admin_config=self._policy,
                system_prompt_override=self._system_prompt_override,
            )
            async with prepared.agent as runtime:
                if self._phase_agents:
                    runtime._sdk_phase_agents = dict(self._phase_agents)
                register_python_tools(runtime, self._python_tools)
                for url in opts.add_web_context:
                    await runtime.ask(f"add_web_context {url}")
                self._usage_start = len(usage_history(getattr(runtime, "model_client", None)))
                self._initial_servers = frozenset(getattr(runtime, "_active_servers", ()))
                self._initial_okf_enabled = bool(getattr(runtime, "_okf_enabled", False))
                if not self._ready.done():
                    self._ready.set_result(None)
                while True:
                    item = await self._queue.get()
                    if item is None:
                        return
                    action, payload, future = item
                    if future.cancelled() or self._closed:
                        if not future.done():
                            future.set_exception(RuntimeError("Agent beendet."))
                        continue
                    self._active_future = future
                    from .session_phases import active_sdk_phases
                    worker_token = active_sdk_phases.set((*active_sdk_phases.get(), self))
                    try:
                        # The worker owns the MCP AnyIO scopes, so the running
                        # ask must execute and be cancelled on this same task.
                        if action == "ask":
                            result = await self._run_with_events(runtime, *payload) if isinstance(payload, tuple) else await self._run_with_events(runtime, payload)
                        elif action == "native_phase":
                            from .session_phases import run_session_phase
                            result = await run_session_phase(runtime, payload)
                        elif action == "reset_history":
                            runtime.reset_history()
                            result = None
                        elif action == "reset":
                            runtime.reset_history()
                            runtime._session_approved_tools.clear()
                            runtime._disabled_tools.clear()
                            if getattr(runtime, "_okf_options", None) is not None:
                                runtime.set_okf_enabled(enabled=self._initial_okf_enabled)
                            current_servers = frozenset(getattr(runtime, "_active_servers", ()))
                            for server in sorted(current_servers - self._initial_servers):
                                await runtime.disable_server(server)
                            for server in sorted(self._initial_servers - current_servers):
                                await runtime.enable_server(server)
                            self._usage_start = len(usage_history(getattr(runtime, "model_client", None)))
                            result = None
                        elif action == "add_context":
                            result = add_reference_context(runtime, payload[0], payload[1])
                        elif action == "mcp_call_tool":
                            result = await execute_direct_tool(runtime, payload[0], payload[1])
                        elif action == "list_tools":
                            result = available_tools(runtime)
                        elif action == "get_state":
                            result = session_state(runtime, usage_start=self._usage_start)
                        elif action == "enable_server":
                            result = await runtime.enable_server(payload)
                        elif action == "disable_server":
                            result = await runtime.disable_server(payload)
                        else:
                            raise RuntimeError(f"Unknown SDK action: {action}")
                    except asyncio.CancelledError:
                        if self._closed:
                            if not future.done():
                                future.cancel()
                            raise
                        if not future.cancelled():
                            # A runtime/tool-originated CancelledError ends the
                            # worker. Settle this active request before exiting:
                            # the queue-drain cleanup only covers waiting
                            # requests and the caller must never hang.
                            future.set_exception(RuntimeError(
                                "Agent worker was terminated during the call "
                                "unerwartet abgebrochen."
                            ))
                            raise
                        # Match the API worker: keep MCP sessions alive after
                        # interrupting only this request.
                        worker = asyncio.current_task()
                        if worker is not None:
                            while worker.cancelling():
                                worker.uncancel()
                    except Exception as exc:
                        if not future.done():
                            future.set_exception(exc)
                    else:
                        if not future.done():
                            future.set_result(result)
                    finally:
                        active_sdk_phases.reset(worker_token)
                        self._active_future = None
        except asyncio.CancelledError:
            if not self._ready.done():
                # This is an intentional startup abort, not a startup error.
                # Cancel instead of setting an unobserved exception.
                self._ready.cancel()
            raise
        except BaseException as exc:
            if not self._ready.done():
                self._ready.set_exception(exc)
            raise
        finally:
            if self._queue is not None:
                while not self._queue.empty():
                    item = self._queue.get_nowait()
                    if item is not None and not item[2].done():
                        item[2].set_exception(RuntimeError("Agent beendet."))

    async def ask(self, prompt: str, *, images: tuple[ImageAttachment, ...] = ()) -> AgentResult:
        images = tuple(images)
        normalize_images(images)
        if not isinstance(prompt, str) or (not prompt.strip() and not images):
            raise ValueError("Prompt darf nicht leer sein.")
        if self._closed or self._worker_task is None or self._queue is None:
            raise RuntimeError("Agent ist nicht gestartet.")
        if self._worker_task.done():
            raise RuntimeError("Agenten-Worker ist beendet.")
        return await self._request("ask", (prompt, images) if images else prompt)

    async def _request(self, action: str, payload: Any = None) -> Any:
        from .session_phases import active_sdk_phases
        if self in active_sdk_phases.get() or asyncio.current_task() is self._worker_task:
            raise RuntimeError("Cannot reenter the SDK session during its native phase run.")
        if self._closed or self._worker_task is None or self._queue is None or self._worker_task.done():
            raise RuntimeError("Agent ist nicht gestartet.")
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        await self._queue.put((action, payload, future))
        try:
            return await future
        except asyncio.CancelledError:
            # asyncio.wait_for() and cancelled notebook cells cancel their
            # waiting Future, not the worker that runs the LLM/tool loop.
            # Cancel only when this request is currently active.
            future.cancel()
            if (
                self._active_future is future
                and self._worker_task is not None
                and not self._worker_task.done()
            ):
                self._worker_task.cancel()
            raise

    async def add_context(self, value: Any, *, name: str | None = None) -> str:
        """Add string-converted reference data for subsequent queries."""
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise ValueError("Context name must be a nonempty string")
        text = str(value)
        return await self._request("add_context", (text, name))

    async def reset_history(self) -> None:
        """Forget conversation and evidence while keeping session approvals."""
        await self._request("reset_history")

    async def reset(self) -> None:
        """Reset history and approvals, restoring initial server state."""
        await self._request("reset")

    async def list_tools(self) -> tuple[ToolInfo, ...]:
        """Inspect currently available tools and approval requirements."""
        return await self._request("list_tools")

    async def get_state(self) -> SessionState:
        """Snapshot session metadata without exposing conversation contents."""
        return await self._request("get_state")

    async def enable_server(self, server_name: str) -> bool:
        """Enable a configured MCP server via the owning worker."""
        return await self._request("enable_server", server_name)

    async def disable_server(self, server_name: str) -> bool:
        """Disable a running MCP server via the owning worker."""
        return await self._request("disable_server", server_name)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._worker_task is None:
            return
        if not (self._queue is not None):
            raise AssertionError("Runtime invariant failed: self._queue is not None")
        starting = self._ready is not None and (
            not self._ready.done() or self._ready.cancelled()
        )
        if starting and self._ready is not None and not self._ready.done():
            # Cancelling a task before its first execution bypasses _worker's
            # try/finally. Explicitly settle the startup waiter here rather
            # than relying on the worker to report its own cancellation.
            self._ready.cancel()
        if not self._worker_task.done():
            active = self._active_future
            if starting or active is not None:
                # Startup and active model/tool calls must be interrupted.
                # The worker still closes its own MCP/AnyIO scopes.
                if active is not None:
                    active.cancel()
                self._worker_task.cancel()
            else:
                await self._queue.put(None)
        try:
            await self._worker_task
        except asyncio.CancelledError:
            pass
        finally:
            self._worker_task = None
            if self._event_worker is not None:
                self._event_worker.cancel()
                try:
                    await self._event_worker
                except asyncio.CancelledError:
                    pass
                self._event_worker = None
                self._event_queue = None

    async def __aenter__(self) -> Agent:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()
