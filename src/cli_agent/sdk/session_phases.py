"""Session-bound native phase agents.

The native graph runs in the caller's Pydantic AI application. A lease reserves
the SDK worker for that graph's lifetime: only that worker prepares retrieval
and executes managed effects. No raw MCP sessions or mutable product registry
are handed to the native application.
"""
from __future__ import annotations

import asyncio
import copy
import json
from contextlib import contextmanager, suppress
from contextvars import ContextVar

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.toolsets import ExternalToolset

from cli_agent.native.phase_contracts import PHASE_CONTRACTS, KnowledgeDependencies, SubAgentDependencies
from cli_agent.native.provider import native_messages, native_tool_definition

BOUND_PHASES = frozenset({"main", "planning", "knowledge", "sub"})
active_sdk_phases: ContextVar[tuple[object, ...]] = ContextVar("cli_agent_active_sdk", default=())


class PhaseLease:
    """One graph, one exclusive worker request and one fresh effect registry."""

    def __init__(self, phase, prompt):
        self.phase, self.prompt = phase, prompt
        self.ready = asyncio.get_running_loop().create_future()
        self.commands = asyncio.Queue()
        self.task: asyncio.Task | None = None
        self.completed = False

    async def wait(self, future):
        # If startup, the session, or the worker dies, no command may hang.
        task = self.task
        if task is None:
            raise RuntimeError("The phase worker has not been started.")
        await asyncio.wait((future, task), return_when=asyncio.FIRST_COMPLETED)
        if future.done():
            return future.result()
        await task
        raise RuntimeError(f"No active {self.phase} phase. Check the SDK configuration.")

    async def call(self, operation, value=None):
        task = self.task
        if task is None:
            raise RuntimeError("The phase worker has not been started.")
        if task.done():
            await task
            raise RuntimeError("The phase worker is no longer active.")
        future = asyncio.get_running_loop().create_future()
        self.commands.put_nowait((operation, value, future))
        try:
            return await self.wait(future)
        finally:
            if not future.done():
                future.cancel()

    async def serve(self, runner, resolve, messages, budget, *, validate=None, instructions=None):
        """Runs on the worker, inside the existing phase setup/teardown."""
        if self.ready.done():
            raise RuntimeError("A native phase lease can only serve one graph.")
        from cli_agent.native.evidence import evidence_capabilities
        if self.phase in {"main", "sub"}:
            caps = evidence_capabilities(runner, override=True)
            if caps:
                runner.hosted_evidence = caps[-1]
                runner.hosted_evidence.cleanup_enabled = self.phase == "main"
                runner.hosted_evidence._last_cleanup_state = copy.deepcopy(runner.hosted_evidence.session.evidences)
        self.ready.set_result((copy.deepcopy(messages[1:]), budget))
        while True:
            operation, value, future = await self.commands.get()
            if future.cancelled():
                continue
            try:
                if operation == "tools":
                    runner.offered = runner.get_tools()
                    result = copy.deepcopy(runner.offered)
                elif operation == "evidence_projection":
                    capability = getattr(runner, "hosted_evidence", None)
                    if capability is None:
                        result = value
                    else:
                        from types import SimpleNamespace
                        result = await capability.project_registered_request(
                            SimpleNamespace(model=None, run_id="session-phase"), value)
                elif operation == "evidence_capture":
                    capability = getattr(runner, "hosted_evidence", None)
                    if capability is not None:
                        from types import SimpleNamespace
                        capability.capture_registered_returns(SimpleNamespace(model=None, run_id="session-phase"), value)
                    result = None
                elif operation == "instructions":
                    result = await instructions() if instructions else messages[0]["content"]
                elif operation == "resolve":
                    result = await resolve(None, value)
                elif operation == "validate":
                    result = validate(value) if validate else value
                elif operation == "usage":
                    from cli_agent.models.model import TokenUsage
                    history = getattr(runner.agent.model_client, "usage_history", None)
                    if isinstance(history, list):
                        history.append(TokenUsage(value.input_tokens, value.output_tokens,
                                                  value.input_tokens + value.output_tokens)
                                       if value.input_tokens or value.output_tokens else None)
                    result = None
                elif operation == "finish":
                    # Validate again independently of caller-controlled deps.
                    output = validate(value) if validate else value
                    if isinstance(output, str):
                        if not output.strip():
                            raise ValueError("Phase returned no text.")
                        result = output
                    else:
                        result = PHASE_CONTRACTS[self.phase][1].model_validate(output).model_dump_json()
                    self.completed = True
                    future.set_result(None)
                    return result
                else:
                    raise RuntimeError("Unknown phase operation.")
            except Exception as exc:
                if not future.done():
                    future.set_exception(exc)
            else:
                if not future.done():
                    future.set_result(result)


class SessionPhaseToolset(ExternalToolset):
    """Native external tools registered on the agent at construction time."""

    def __init__(self):
        super().__init__([], id="cli-agent-session-effects")
        self.lease: ContextVar[PhaseLease | None] = ContextVar("cli_agent_phase_lease", default=None)

    def active_lease(self):
        lease = self.lease.get()
        if lease is None or lease.completed:
            raise RuntimeError("Session tools require their native phase capability and an active SDK run.")
        return lease

    async def get_tools(self, ctx):
        offered = await self.active_lease().call("tools")
        # Never mutate the shared definition: catalogs are per native run.
        return await ExternalToolset(
            [native_tool_definition(t, require_schema=False) for t in offered], id=self.id,
        ).get_tools(ctx)


class SessionPhaseCapability(AbstractCapability):
    """Public native lifecycle hooks; the graph is not wrapped in another Agent."""

    def __init__(self, sdk, phase, toolset):
        self.sdk, self.phase, self.toolset = sdk, phase, toolset
        self.initial = None
        self.requests = 0

    async def for_run(self, ctx):
        return SessionPhaseCapability(self.sdk, self.phase, self.toolset)

    def get_instructions(self):
        async def instructions(ctx: RunContext) -> str:
            return await self.toolset.active_lease().call("instructions")
        return instructions

    async def wrap_run(self, ctx, *, handler):
        # The worker is occupied until this run exits, preventing tool catalogs
        # and approval/evidence state from changing under a concurrent ask().
        prompt = ctx.prompt
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("A session-bound phase requires a nonempty text prompt.")
        if self.sdk in active_sdk_phases.get():
            raise RuntimeError("Cannot recursively run a session-bound phase.")
        if self.sdk._worker_task is asyncio.current_task():
            raise RuntimeError("Cannot run a session-bound native agent on its own SDK worker.")
        if isinstance(ctx.deps, KnowledgeDependencies) and self.phase == "knowledge":
            ctx.deps.retrieved.clear()
            ctx.deps.known_tokens.clear()
        elif isinstance(ctx.deps, SubAgentDependencies) and self.phase == "sub":
            ctx.deps.new_evidence_ids.clear()
            ctx.deps.evidences.clear()
        lease = PhaseLease(self.phase, prompt)
        lease.task = asyncio.create_task(self.sdk._request("native_phase", lease))
        token = self.toolset.lease.set(lease)
        sdk_token = active_sdk_phases.set((*active_sdk_phases.get(), self.sdk))
        try:
            self.initial, self.budget = await lease.wait(lease.ready)
            result = await handler()
            # No output from an external/approval handoff is a valid product result.
            output_type = PHASE_CONTRACTS[self.phase][1]
            if not isinstance(result.output, output_type):
                raise ValueError("Unexpected native phase result type.")
            if self.phase in {"main", "sub"}:
                await lease.call("evidence_capture", copy.deepcopy(result.all_messages()))
            await lease.call("finish", result.output)
            payload = await lease.task
            # Source data is returned only after host selection/assembly,
            # never from a model-supplied token mapping.
            if isinstance(ctx.deps, KnowledgeDependencies) and self.phase == "knowledge":
                if payload is not None:
                    ctx.deps.retrieved.update(json.loads(payload))
                ctx.deps.known_tokens.update(result.output.selected_okf_tokens)
            elif isinstance(ctx.deps, SubAgentDependencies) and self.phase == "sub":
                ctx.deps.new_evidence_ids.update(payload["evidence_ids"])
                ctx.deps.evidences.update(payload["evidences"])
            return result
        finally:
            self.toolset.lease.reset(token)
            active_sdk_phases.reset(sdk_token)
            if not lease.task.done():
                lease.task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await lease.task

    async def process_history(self, ctx, messages):
        # Supply actual root/search results and reference context as user data,
        # not instructions. Keep them in the native history so independently
        # embedded agents can inspect the retrieval via result.all_messages().
        if self.initial is not None:
            initial, self.initial = self.initial, None
            return [*messages, *native_messages(initial)]
        return messages

    async def wrap_model_request(self, ctx, *, request_context, handler):
        # If close() tears down the worker during an in-flight model request,
        # abort that request too, not just later tool dispatch.
        lease = self.toolset.active_lease()
        request = asyncio.create_task(handler(request_context))
        try:
            return await lease.wait(request)
        finally:
            if not request.done():
                request.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await request

    async def after_model_request(self, ctx, *, request_context, response):
        await self.toolset.active_lease().call("usage", response.usage)
        return response

    async def before_model_request(self, ctx, request_context):
        self.requests += 1
        if self.requests > self.budget + 8:
            raise RuntimeError("Configured phase request budget exceeded.")
        if self.phase in {"main", "sub"}:
            from dataclasses import replace
            projected = await self.toolset.active_lease().call("evidence_projection", copy.deepcopy(list(request_context.messages)))
            return replace(request_context, messages=projected)
        return request_context

    async def handle_deferred_tool_calls(self, ctx, *, requests):
        return await self.toolset.active_lease().call("resolve", requests)

    async def after_output_validate(self, ctx, *, output_context, output):
        return await self.toolset.active_lease().call("validate", output)


@contextmanager
def _standalone_task(runtime, prompt):
    """Fresh turn state; share connections, policy, approvals and active skills.

    Native message_history belongs to the calling application, not SDK chat.
    Restore chat/evidence state even when a native run fails or is cancelled.
    """
    from cli_agent.context.agent_knowledge import reset_knowledge_reentry_context
    from cli_agent.runtime.knowledge_diagnostics import clear_knowledge_contexts
    from cli_agent.runtime.planning import clear_planning_context
    from cli_agent.runtime.image_extraction import ImageContext
    from cli_agent.state.evidence_cleanup import reset_cleanup_tracking
    from cli_agent.state.product_evidence import ProductEvidenceSession

    names = (
        "history", "_evidence_state", "_sub_runs", "_image_context", "_image_reentry_calls",
        "_request_tool_calls", "_knowledge_reentry_calls", "_knowledge_reentry_seen",
        "_knowledge_original_request", "_knowledge_selected_sources", "_knowledge_sources_truncated",
        "_knowledge_context_runs", "_active_knowledge_context", "_planning_context_run", "_planning_active",
        "_last_working_messages", "_last_working_tools", "_cleanup_question", "_cleanup_runs",
        "_evidence_validation_runs", "_cleanup_run_sequence", "_cleanup_tool_call_count",
        "_cleanup_last_tool_count", "_cleanup_plan_dirty", "_cleanup_last_evidences",
    )
    missing = object()
    previous = {name: getattr(runtime, name, missing) for name in names}
    try:
        runtime.history = []
        runtime._sub_runs = []
        runtime._image_context = ImageContext()
        runtime._image_reentry_calls = 0
        runtime._request_tool_calls = 0
        runtime._knowledge_reentry_calls = 0
        runtime._knowledge_reentry_seen = set()
        runtime._last_working_messages = []
        runtime._last_working_tools = []
        if runtime._evidence_state is not None:
            runtime._evidence_state = ProductEvidenceSession()
            runtime._evidence_state.begin_task()
        clear_knowledge_contexts(runtime)
        clear_planning_context(runtime)
        reset_knowledge_reentry_context(runtime, prompt)
        reset_cleanup_tracking(runtime, prompt)
        yield
    finally:
        for name, value in previous.items():
            if value is missing:
                runtime.__dict__.pop(name, None)
            else:
                setattr(runtime, name, value)


async def run_session_phase(runtime, lease: PhaseLease):
    """Prepare a real phase, then serve the caller's native graph on the worker."""
    from cli_agent.native.runtime import ProductPhase
    from cli_agent.runtime.product_phase import PhaseRunState
    from cli_agent.runtime.planning import run_planning, _planning_system_prompt
    from cli_agent.state.sub_runs import execute_sub_run
    from cli_agent.security.audit import record_security_event

    phase, prompt = lease.phase, lease.prompt
    record_security_event(runtime, "phase_agent_export", "active", identifier=phase)

    async def product_runner(**kwargs):
        kwargs["state"] = kwargs.pop("run_state", None) or PhaseRunState()
        kwargs.setdefault("knowledge_state", None)
        kwargs.setdefault("max_concept_reads", None)
        runner = ProductPhase(runtime, **kwargs)
        messages = runner.messages
        async def instructions():
            if phase == "main":
                from cli_agent.native.skill_snapshots import render_active_skills
                manager = getattr(runtime, "_skills", None)
                section = runtime._skill_prompt_section(rendered_skills=await render_active_skills(getattr(manager, "active", {})))
                return messages[0]["content"] + ("\n\n" + section if section else "")
            return messages[0]["content"]
        def validate(output):
            if phase == "main":
                from pydantic_ai import ModelRetry
                if not isinstance(output, str) or not output.strip():
                    raise ModelRetry("Return a nonempty answer.")
                if runtime.response_format == "json":
                    from cli_agent.runtime.agent_conversation import _normalize_json_response
                    from cli_agent.models.json_contract import json_contract_error
                    output, error = _normalize_json_response(output)
                    if error is None and runtime.output_schema is not None:
                        error = json_contract_error(output, runtime.output_schema)
                    if error is not None:
                        raise ModelRetry("Return JSON satisfying the configured response contract: " + error)
                return output
            return runner.validate_native(output)
        output = await lease.serve(runner, runner.resolve_native, messages, runner.max_tool_calls,
                                   validate=validate, instructions=instructions)
        messages.append({"role": "assistant", "content": output})
        return output

    async def planning_runner(preparation, resolve, messages, budget):
        async def instructions():
            return await _planning_system_prompt(runtime, preparation.get_tools())
        return await lease.serve(preparation, resolve, messages, budget, instructions=instructions)

    with _standalone_task(runtime, prompt):
        if phase == "knowledge":
            payload = await runtime._collect_knowledge(prompt, phase_runner=product_runner)
            if not lease.completed:
                raise RuntimeError("No configured active Knowledge backend or retrieval preflight failed.")
            return payload
        if phase == "planning":
            result = await run_planning(runtime, prompt, phase_runner=planning_runner)
            if not lease.completed or result.status != "completed":
                raise RuntimeError("Standalone planning failed.")
            return None
        if phase == "sub":
            # Use the actual delegation constraints, no coordinator evidence
            # or plan is implicitly transferred from the SDK conversation.
            result = await execute_sub_run(runtime, {"task": prompt, "skills": []}, phase_runner=product_runner)
            if not lease.completed:
                raise RuntimeError("Standalone sub-run failed.")
            return {"evidence_ids": result["evidence_ids"], "evidences": {
                i: copy.deepcopy(runtime._evidence_state.evidences[i]) for i in result["evidence_ids"]
            }}
        if phase != "main":
            raise ValueError("Unsupported session-bound phase.")
        reference = runtime._build_reference_context_message(knowledge=None)
        messages = [{"role": "system", "content": runtime._build_system_prompt(has_reference_context=reference is not None)}]
        if reference is not None:
            messages.append({"role": "user", "content": reference})
        evidence = runtime._evidence_state
        messages.append(evidence.user_message_for_model(prompt, current=True) if evidence is not None else
                        {"role": "user", "content": prompt})
        await product_runner(messages=messages, tools=runtime._model_tools(), routes=runtime._tool_routes,
                             enabled_server_names=set(runtime._active_servers), max_tool_calls=runtime.max_tool_calls,
                             phase="main")
        return None
