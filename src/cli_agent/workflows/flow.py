from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import asyncio
import contextvars
import copy
import logging
import hashlib
import json
import os
import re
import sys
import tomllib
import traceback
from cli_agent.workflows import flow_compact_checkpoints as compact_checkpoints
from cli_agent.workflows import flow_invocation as invocation
from dataclasses import dataclass, replace
from pathlib import Path, PurePath, PureWindowsPath
from typing import Any, Callable

from cli_agent import __version__
from cli_agent.interfaces.cli import _show_mcp_user_message, approve_tool_call
from cli_agent.settings.admin_config import AdminConfig, load_admin_config
from cli_agent.settings.config import AppConfig, default_config_file, load_config, validate_skill_names
from cli_agent.settings.output_labels import is_sidecar, sidecar_path, validate_mode, effective_mode, validate_position
from cli_agent.platform.execution import (
    ApprovalCallback,
    ExecutionDependencies,
    ConversationRunOptions,
    OneShotRunOptions,
    apply_named_mcp_overrides,
    build_preapproval_callback,
    resolve_excluded_paths,
    run_conversation,
    run_once,
)
from cli_agent.context.file_context import (
    is_local_agent_command,
    prepare_file_options,
    prepare_output_target,
    prepare_ai_sidecar,
    matching_ai_sidecar,
    prepare_prompt_file,
    _prepare_llm_input_file,
    read_existing_output_text,
)
from cli_agent.workflows.flow_json_operations import transform_json
from cli_agent.workflows.flow_json_validation import validate_okf_plan, build_okf_manifest, prepare_doctrine_concept_batches, assemble_doctrine_concept_plan, prepare_section_outline_tasks, assemble_section_outlines, build_doctrine_taxonomy_profile, prepare_doctrine_consolidation_batches, assemble_doctrine_consolidation
from cli_agent.workflows.flow_filesystem_operations import inventory_directory, markdown_sections, MAX_INVENTORY_ENTRIES, _workspace_directory
from cli_agent.workflows.flow_json_grouping import group_assigned_items, verify_assigned_coverage
from cli_agent.workflows.flow_route_normalization import canonicalize_group_routes
from cli_agent.workflows.flow_python_script import prepare_script_config, run_script
from cli_agent.workflows.flow_output_validator import prepare_validator_config, validate_answer
from cli_agent.workflows.flow_skill import create_session, validate_inventory, validate_script
from cli_agent.runtime.skills import SkillManager, validate_skill_resources
from cli_agent.workflows.flow_json_relations import (
    project_fields, join_by_alias, validate_partition, validate_allowed_values,
)
from cli_agent.security.filesystem_security import (
    path_entry_is_symlink_or_reparse, regular_file_has_multiple_links,
    validate_portable_relative_path, exact_path_prefix,
)
from cli_agent.security.local_sources import resolve_local_source, validate_windows_local_spelling
from cli_agent.platform.logging_setup import configure_logging
from cli_agent.models.model import ModelRetryPolicy
from cli_agent.platform.telemetry import (
    trace_flow_step, trace_flow_operation, trace_flow_invocation,
    configure_telemetry, effective_telemetry, telemetry_scope,
)
from cli_agent.settings.config import TelemetryConfig
from cli_agent.settings.project_config import MAX_SYSTEM_PROMPT_BYTES
from cli_agent.workflows.flow_models import FlowSystemPrompt
from cli_agent.models.prompt_template import PromptTemplate
from cli_agent.interfaces.terminal_output import sanitize_terminal_text
from cli_agent.state.agent_types import UserMessageCallback

@dataclass
class _FlowDiagnosticState:
    """Mutable state shared with tasks spawned from the current CLI context."""

    details: str = ""


_flow_diagnostic_context: contextvars.ContextVar[
    _FlowDiagnosticState | None
] = contextvars.ContextVar("flow_diagnostic_context", default=None)
_flow_logger = logging.getLogger(__name__)


def _set_flow_diagnostic(
    *, phase: str, flow: Path, namespace: str = "",
    step: str | None = None, iteration_id: str | None = None,
    output: Path | None = None,
) -> None:
    parts = [f"phase={phase}", f"flow={flow}"]
    if step is not None:
        parts.append(f"step={namespace}{step}")
    if iteration_id is not None:
        parts.append(f"iteration={iteration_id}")
    if output is not None:
        parts.append(f"output={output}")
    state = _flow_diagnostic_context.get()
    if state is None:
        state = _FlowDiagnosticState()
        _flow_diagnostic_context.set(state)
    # asyncio copies the context but preserves references to mutable values.
    state.details = " | ".join(parts)


MAX_FLOW_STEPS = 100
MAX_FOREACH_ITEMS = 1000
MAX_CONFIGURED_FOREACH_ITEMS = 10000
MAX_FLOW_FILE_BYTES = 1_000_000
MAX_STRUCTURED_OUTPUT_BYTES = 100_000_000
MAX_JSON_INPUT_FILES = 1000
MAX_JSON_INPUT_TOTAL_BYTES = 100_000_000
MAX_SUBFLOW_DEPTH = 8
MAX_SUBFLOW_GRAPH_EXPANSIONS = 10_000
MAX_DYNAMIC_CHECKPOINT_CANDIDATES = 20_000
MAX_DYNAMIC_CHECKPOINT_TOTAL_BYTES = 200_000_000

_STEP_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*\Z")
_ITEM_EXPR = re.compile(
    r"\$\{item(?:\.([A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))?\}"
)
_ITERATION_ID_EXPR = re.compile(r"\$\{iteration\.id\}")
_CONVERSATION_ITEM_EXPR = re.compile(
    r"\$\{conversation\.item(?:\.([A-Za-z_][A-Za-z0-9_-]*"
    r"(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))?\}"
)
_PREVIOUS_OUTPUT_EXPR = re.compile(
    r"\$\{previous_output(?:\.([A-Za-z_][A-Za-z0-9_-]*"
    r"(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))?\}"
)
_INPUT_EXPR = re.compile(
    r"\$\{input(?:\.([A-Za-z_][A-Za-z0-9_-]*"
    r"(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))?\}"
)
_GLOBAL_INPUT_EXPR = re.compile(r"\$\{var\.([A-Za-z_][A-Za-z0-9_-]*)\}")
_GLOBAL_INPUT_START_EXPR = re.compile(r"\$\{\s*var\b", re.IGNORECASE)
_DYNAMIC_VALUE_EXPR = re.compile(
    r"\$\{(?:(?P<iteration>iteration\.id)"
    r"|item(?:\.(?P<item_path>[A-Za-z_][A-Za-z0-9_-]*"
    r"(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))?"
    r"|conversation\.item(?:\.(?P<conversation_path>[A-Za-z_][A-Za-z0-9_-]*"
    r"(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))?"
    r"|previous_output(?:\.(?P<previous_output_path>[A-Za-z_][A-Za-z0-9_-]*"
    r"(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))?"
    r"|input(?:\.(?P<input_path>[A-Za-z_][A-Za-z0-9_-]*"
    r"(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))?"
    r"|steps\.(?P<step_output_id>[A-Za-z_][A-Za-z0-9_-]*)\.output"
    r"(?:\.(?P<step_output_path>[A-Za-z_][A-Za-z0-9_-]*"
    r"(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))?)\}"
)
_JSON_INPUT_ITERATE = re.compile(
    r"(?:input|item)(?:\.[A-Za-z_][A-Za-z0-9_-]*)+"
    r"(?:\[\](?:\.[A-Za-z_][A-Za-z0-9_-]*)*)*\[\]\Z"
)
_JSON_INPUT_TEMPLATE = re.compile(
    r"\$\{(?:input(?:\.[A-Za-z_][A-Za-z0-9_-]*)+"
    r"|item(?:\.[A-Za-z_][A-Za-z0-9_-]*)*"
    r"|iteration\.id|each(?:\.[A-Za-z_][A-Za-z0-9_-]*)*)\}"
)
_ITERATION_ID = re.compile(r"[A-Za-z0-9_-]+\Z")
_FOREACH = re.compile(
    r"steps\.([A-Za-z_][A-Za-z0-9_-]*)\.output"
    r"(?:\.([A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))?\Z"
)


# Foreach may also consume an existing list from the current flow invocation.
_INPUT_FOREACH = re.compile(
    r"input\.([A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*)\Z"
)


def _foreach_output_source(source: str) -> str | None:
    """Return the producing step ID, or None for a flow-input list."""
    match = _FOREACH.fullmatch(source)
    if match is not None:
        return match.group(1)
    if _INPUT_FOREACH.fullmatch(source):
        return None
    raise ValueError(f"Invalid foreach source: {source!r}.")


from cli_agent.workflows.flow_models import (
    JsonInputSpec, FlowStep, FlowDefinition, _FlowResultValue, _RunStartSnapshot,
)


@dataclass
class _FlowExecutionContext:
    dependencies: ExecutionDependencies
    approval_callback: ApprovalCallback | None
    user_message_callback: UserMessageCallback | None
    claimed_outputs: dict[str, str] | None = None
    reserved_inputs: dict[str, Path] | None = None
    flow_cache: dict[str, FlowDefinition] | None = None
    run_start_snapshots: dict[str, "_RunStartSnapshot"] | None = None
    run_start_checkpoint_paths: tuple[Path, ...] = ()
    run_start_dynamic_checkpoints: dict[tuple[str, str, str], bytes] | None = None
    run_start_compact_markers: dict[str, bytes] | None = None
    # Complete, verified artifact dependencies for each finished invocation.
    completed_invocation_artifacts: dict[str, dict[str, tuple[Path, bool, bool]]] | None = None
    completed_json_outputs: dict[str, bytes] | None = None
    preflight_budget: "_SubflowTraversalBudget" | None = None
    delete_invalid_checkpoints: bool = False
    skill_sessions: dict | None = None

    def __post_init__(self) -> None:
        if self.skill_sessions is None:
            self.skill_sessions = {}
        if self.claimed_outputs is None:
            self.claimed_outputs = {}
        if self.reserved_inputs is None:
            self.reserved_inputs = {}
        if self.flow_cache is None:
            self.flow_cache = {}
        if self.run_start_snapshots is None:
            self.run_start_snapshots = {}
        if self.preflight_budget is None:
            self.preflight_budget = _SubflowTraversalBudget()
        if self.completed_json_outputs is None:
            self.completed_json_outputs = {}
        if self.completed_invocation_artifacts is None:
            self.completed_invocation_artifacts = {}


@dataclass
class _SubflowTraversalBudget:
    expanded_nodes: int = 0

    def consume(self, *, purpose: str) -> None:
        self.expanded_nodes += 1
        if self.expanded_nodes > MAX_SUBFLOW_GRAPH_EXPANSIONS:
            raise ValueError(
                f"Subflow {purpose} exceeds the expansion limit of "
                f"{MAX_SUBFLOW_GRAPH_EXPANSIONS} Flow-Knoten."
            )


def _reject_parent_reference(path: Path, *, purpose: str) -> None:
    text = str(path)
    if ".." in PurePath(text).parts or ".." in PureWindowsPath(text).parts:
        raise ValueError(f"{purpose} must not contain '..'.")


def _workspace_path(
    workspace: Path,
    value: str | Path,
    *,
    purpose: str,
    must_exist: bool,
) -> Path:
    # Reject ambiguous Windows spellings before joining can erase an anchor.
    if os.name == "nt":
        validate_windows_local_spelling(str(value))
    raw = Path(value).expanduser()
    _reject_parent_reference(raw, purpose=purpose)
    if os.name == "nt":
        validate_windows_local_spelling(str(raw))
    windows = PureWindowsPath(str(raw))
    if windows.anchor and not raw.is_absolute():
        raise ValueError(f"{purpose} uses an unsupported Windows drive.")

    lexical = raw if raw.is_absolute() else workspace / raw
    # Do not probe a rejected absolute target (including UNC paths) or use
    # WindowsPath's case-insensitive equality for case-sensitive NTFS roots.
    if not exact_path_prefix(lexical, workspace):
        raise ValueError(f"{purpose} must be inside the fixed workspace: {value}")
    try:
        if os.name == "nt":
            # Refuse remote/unknown drives and reparse ancestors before I/O
            # that could follow them. The canonical check below still catches
            # alternate on-disk spellings such as short-name aliases.
            resolve_local_source(lexical)
        else:
            current = workspace
            for part in lexical.parts[len(workspace.parts):]:
                current = current / part
                if path_entry_is_symlink_or_reparse(current):
                    raise ValueError(f"{purpose} must not contain symlinks or reparse points: {current}")
        resolved = lexical.resolve(strict=must_exist)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{purpose} could not be resolved: {value}: {exc}") from exc
    if not exact_path_prefix(resolved, workspace):
        raise ValueError(f"{purpose} must be inside the fixed workspace: {value}")
    return resolved


def _ensure_output_parent_directory(workspace: Path, output: Path) -> None:
    workspace = workspace.expanduser().resolve()
    try:
        relative_parent = output.parent.relative_to(workspace)
    except ValueError as exc:
        raise ValueError(
            f"Output directory must be inside the fixed workspace: {output.parent}"
        ) from exc

    current = workspace
    for part in relative_parent.parts:
        candidate = current / part
        if path_entry_is_symlink_or_reparse(candidate):
            raise ValueError(
                f"Output directory must not contain symlinks or reparse points: "
                f"{candidate}"
            )
        try:
            candidate.mkdir()
        except FileExistsError:
            pass
        except OSError as exc:
            raise ValueError(
                f"Output directory could not be created: {candidate}: {exc}"
            ) from exc

        if path_entry_is_symlink_or_reparse(candidate) or not candidate.is_dir():
            raise ValueError(
                f"Output directory is not a safe regular directory: {candidate}"
            )
        resolved = candidate.resolve()
        try:
            resolved.relative_to(workspace)
        except ValueError as exc:
            raise ValueError(
                f"Output directory must be inside the fixed workspace: "
                f"{candidate}"
            ) from exc
        current = resolved


def _flow_resource_path(root: Path, value: str | Path, *, purpose: str, must_exist: bool = True) -> Path:
    """Resolve static orchestration resources independently of project data."""
    resolved = _workspace_path(root, value, purpose=purpose, must_exist=must_exist)
    if resolved.is_file() and regular_file_has_multiple_links(resolved):
        raise ValueError(f"{purpose} must not have multiple hardlinks.")
    return resolved


def _flow_source(workspace: Path, path: Path, *, flow_root: Path | None = None) -> Path:
    root = flow_root or workspace
    resolved = _flow_resource_path(
        root,
        path,
        purpose="Flow file",
        must_exist=True,
    )
    if not resolved.is_file():
        raise ValueError(f"Flow file is not a regular file: {resolved}")
    return resolved


def _alternate_case_component(value: str) -> str | None:
    for index, char in enumerate(value):
        swapped = char.swapcase()
        if swapped != char:
            return value[:index] + swapped + value[index + 1 :]
    return None


def _filesystem_is_case_insensitive(path: Path) -> bool:
    """Detect case-insensitive identity using an existing path on that filesystem."""

    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    try:
        resolved = current.resolve(strict=True)
    except OSError:
        return False

    parts = list(resolved.parts)
    for index in range(len(parts) - 1, 0, -1):
        alternate = _alternate_case_component(parts[index])
        if alternate is None:
            continue
        candidate = Path(
            *parts[:index],
            alternate,
            *parts[index + 1 :],
        )
        try:
            if candidate.exists() and os.path.samefile(resolved, candidate):
                return True
        except OSError:
            continue
    return False


def _filesystem_path_key(path: Path) -> str:
    resolved = path.resolve(strict=False)
    value = str(resolved)
    if _filesystem_is_case_insensitive(
        resolved if resolved.exists() else resolved.parent
    ):
        return value.casefold()
    return value


def _case_colliding_step_ids(
    flow: FlowDefinition,
    *,
    workspace: Path,
) -> frozenset[str]:
    if not _filesystem_is_case_insensitive(workspace):
        return frozenset()

    groups: dict[str, list[str]] = {}
    for step in flow.steps:
        groups.setdefault(step.step_id.casefold(), []).append(step.step_id)
    return frozenset(
        step_id
        for group in groups.values()
        if len(group) > 1
        for step_id in group
    )


def _trace_step_for_iteration(
    step: FlowStep,
    *,
    index: int,
    case_colliding_step_ids: frozenset[str],
    iteration_id: str | None = None,
) -> str:
    prefix = (
        f"{step.step_id}.{iteration_id}"
        if step.foreach is not None and iteration_id is not None
        else (
            f"{step.step_id}.foreach-{index}"
            if step.foreach is not None
            else step.step_id
        )
    )
    if step.step_id not in case_colliding_step_ids:
        return prefix

    digest = hashlib.sha256(
        step.step_id.encode("utf-8")
    ).hexdigest()[:16]
    return f"{prefix}.case-{digest}"


def _resolve_subflow_path(
    step: FlowStep,
    *,
    workspace: Path,
) -> Path:
    if step.flow is None:
        raise ValueError(f"Step {step.step_id!r} is not a subflow step.")
    return _flow_resource_path(
        step.flow_root or workspace,
        step.flow,
        purpose=f"Subflow file for step {step.step_id!r}",
        must_exist=True,
    )


def _workspace_local_config_path(
    step: FlowStep,
    *,
    workspace: Path,
    flow_dir: Path,
) -> Path | None:
    config = _resolve_config(step, flow_dir=flow_dir).expanduser()
    try:
        resolved = config.resolve(strict=False)
    except OSError:
        return None
    try:
        resolved.relative_to(workspace)
    except ValueError:
        return None
    return resolved


def _checkpoint_status_input_paths(
    step: FlowStep,
    *,
    workspace: Path,
    flow_input: dict[str, Any] | None,
) -> tuple[Path, ...]:
    """Resolve checkpoint and source inputs; omit unresolved templates only
    during static validation (flow_input=None). Concrete invocations always
    resolve all inputs using the same workspace/symlink checks as execution.
    """
    operation = step.filesystem_operation
    if operation is None or operation["kind"] != "checkpoint_status":
        return ()
    paths: list[Path] = []
    for template in (*operation["paths"], operation["expected_source_path"]):
        if flow_input is None and _INPUT_EXPR.search(template):
            continue
        rendered = (
            _render_input_text(template, flow_input)
            if flow_input is not None else template
        )
        paths.append(_workspace_path(
            workspace, Path(rendered),
            purpose=f"checkpoint_status input for step {step.step_id!r}",
            must_exist=False,
        ))
    return tuple(paths)


def _reserve_checkpoint_status_inputs(
    flow: FlowDefinition,
    *,
    workspace: Path,
    flow_input: dict[str, Any] | None,
    reserved_inputs: dict[str, Path],
    claimed_outputs: dict[str, str] | None = None,
) -> None:
    """Reserve unconditional checkpoint inputs across the entire invocation.

    Conditional candidates must be reconsidered during execution, rather
    than permanently blocking writes when their branch is skipped.
    """
    for step in flow.steps:
        if step.when is not None:
            continue
        operation = step.filesystem_operation
        paths = _checkpoint_status_input_paths(
            step, workspace=workspace, flow_input=flow_input,
        )
        for index, path in enumerate(paths):
            # Only the final source-path entry is releasable, never a
            # candidate checkpoint (even when both normalize to one path).
            if (operation is not None
                    and operation.get("release_source_on_miss")
                    and index == len(paths) - 1):
                continue
            key = _filesystem_path_key(path)
            if claimed_outputs is not None and key in claimed_outputs:
                raise ValueError(
                    f"checkpoint_status input {path} conflicts with already "
                    f"claimed output of {claimed_outputs[key]}."
                )
            reserved_inputs[key] = path


def _reserve_conditional_checkpoint_status_inputs(
    flow: FlowDefinition,
    *,
    workspace: Path,
    flow_input: dict[str, Any],
    outputs: dict[str, str],
    output_json: dict[str, bool],
    statuses: dict[str, str],
    reserved_inputs: dict[str, Path],
    claimed_outputs: dict[str, str],
) -> None:
    """Protect conditional read inputs for the current execution frontier.

    False branches do not protect anything. True and unresolved branches
    remain protected, since an earlier writer must not corrupt a checkpoint
    before its condition can be decided. The caller owns a fresh per-step
    dictionary so these speculative reservations never become permanent.
    """
    for step in flow.steps:
        operation = step.filesystem_operation
        if operation is None or operation["kind"] != "checkpoint_status":
            continue
        if step.when is None and not operation.get("release_source_on_miss"):
            continue
        condition = _evaluate_when(
            step.when, outputs=outputs, statuses=statuses,
            flow_input=flow_input, allow_unknown=True,
            output_json=output_json,
        )
        if condition is False:
            continue
        paths = _checkpoint_status_input_paths(
            step, workspace=workspace, flow_input=flow_input,
        )
        for index, path in enumerate(paths):
            if (operation.get("release_source_on_miss")
                    and index == len(paths) - 1):
                # Release only once this exact first-step check has produced
                # a confirmed miss; unresolved checks fail closed.
                if step.step_id in outputs:
                    checked = _parse_structured_output(
                        outputs[step.step_id], step_id=step.step_id,
                    )
                    if (isinstance(checked, dict)
                            and checked.get("completed") is False):
                        continue
            key = _filesystem_path_key(path)
            if key in claimed_outputs:
                raise ValueError(
                    f"Aktive checkpoint_status input {path} conflicts "
                    f"with output of {claimed_outputs[key]}."
                )
            reserved_inputs[key] = path


def _has_checkpoint_status_descendant(
    flow: FlowDefinition,
    *,
    workspace: Path,
    cache: dict[str, FlowDefinition],
    stack: tuple[str, ...] = (),
) -> bool:
    key = _filesystem_path_key(flow.source)
    if key in stack or len(stack) >= MAX_SUBFLOW_DEPTH:
        raise ValueError("Cyclic or excessively nested subflow.")
    next_stack = (*stack, key)
    for step in flow.steps:
        if (step.filesystem_operation is not None
                and step.filesystem_operation["kind"] == "checkpoint_status"):
            return True
        if step.flow is not None:
            child = _load_subflow_definition(
                step, workspace=workspace, cache=cache,
            )
            if _has_checkpoint_status_descendant(
                child, workspace=workspace, cache=cache,
                stack=next_stack,
            ):
                return True
    return False


def _reserve_future_child_checkpoint_inputs(
    flow: FlowDefinition,
    *,
    workspace: Path,
    cache: dict[str, FlowDefinition],
    flow_input: dict[str, Any],
    outputs: dict[str, str],
    output_json: dict[str, bool],
    statuses: dict[str, str],
    reserved_inputs: dict[str, Path],
    claimed_outputs: dict[str, str],
    budget: _SubflowTraversalBudget | None = None,
    stack: tuple[str, ...] = (),
    exclude_invocation: tuple[str, str | None] | None = None,
    completed_invocations: set[tuple[str, str | None]] | None = None,
) -> None:
    """Reserve resolvable future checkpoint inputs before any intervening write.

    A child input depending on a freshly produced model result cannot be
    reserved at run start. Re-run this bounded projection before each step
    using the outputs already produced by its parent invocation. Each scan
    has a fresh expansion budget; recursively visited children share that
    scan's budget, but identical scans must not exhaust the main preflight
    budget just because a flow contains more steps.
    """
    scan_budget = budget if budget is not None else _SubflowTraversalBudget()
    scan_budget.consume(purpose="checkpoint input reservation")
    flow_key = _filesystem_path_key(flow.source)
    if flow_key in stack or len(stack) >= MAX_SUBFLOW_DEPTH:
        raise ValueError("Cyclic or excessively nested subflow.")
    next_stack = (*stack, flow_key)
    for step in flow.steps:
        if step.flow is None or statuses.get(step.step_id) in {"completed", "skipped"}:
            continue
        condition = _evaluate_when(
            step.when, outputs=outputs, statuses=statuses,
            flow_input=flow_input, allow_unknown=True,
            output_json=output_json,
        )
        if condition is False:
            continue
        if not _subflow_inputs_resolvable_at_run_start(
            step, available_outputs=outputs,
        ):
            continue
        source_id = (
            _foreach_output_source(step.foreach)
            if step.foreach is not None else None
        )
        if source_id is not None and source_id not in outputs:
            continue
        items = _foreach_items(
            step, outputs=outputs, flow_input=flow_input,
        )
        iteration_ids = _iteration_ids(
            step, items=items, flow_input=flow_input,
        )
        child = _load_subflow_definition(
            step, workspace=workspace, cache=cache,
        )
        if not _has_checkpoint_status_descendant(
            child, workspace=workspace, cache=cache,
        ):
            continue
        _validate_subflow_interface(step, child)
        for item, iteration_id in zip(items, iteration_ids):
            # A child's own speculative inputs must be recalculated from
            # its live statuses. Parent and sibling reservations still apply.
            invocation = (step.step_id, iteration_id)
            if (exclude_invocation == invocation
                    or (completed_invocations is not None
                        and invocation in completed_invocations)):
                continue
            if _evaluate_when(
                step.when, outputs=outputs, statuses=statuses,
                flow_input=flow_input, item=item,
                iteration_id=iteration_id, allow_unknown=True,
                output_json=output_json,
            ) is False:
                continue
            child_input = _render_subflow_inputs(
                step, item=item, iteration_id=iteration_id,
                outputs=outputs, output_json=output_json,
                flow_input=flow_input,
            )
            _reserve_checkpoint_status_inputs(
                child, workspace=workspace, flow_input=child_input,
                reserved_inputs=reserved_inputs,
                claimed_outputs=claimed_outputs,
            )
            _reserve_conditional_checkpoint_status_inputs(
                child, workspace=workspace, flow_input=child_input,
                outputs={}, output_json={}, statuses={},
                reserved_inputs=reserved_inputs,
                claimed_outputs=claimed_outputs,
            )
            # Descendants depending only on declared child inputs can be
            # reserved before the child starts as well.
            _reserve_future_child_checkpoint_inputs(
                child, workspace=workspace, cache=cache,
                flow_input=child_input, outputs={}, output_json={},
                statuses={}, reserved_inputs=reserved_inputs,
                claimed_outputs=claimed_outputs, budget=scan_budget,
                stack=next_stack,
            )


def _reserved_flow_input_paths(
    flow: FlowDefinition,
    *,
    workspace: Path,
    reserve_checkpoint_inputs: bool = True,
) -> dict[str, Path]:
    flow_dir = flow.source.parent
    reserved: dict[str, Path] = {
        _filesystem_path_key(flow.source): flow.source,
    }
    if flow.invocation_input_file is not None:
        path = flow.invocation_input_file
        reserved[_filesystem_path_key(path)] = path
    if flow.system_prompt is not None:
        path = flow.system_prompt.path
        reserved[_filesystem_path_key(path)] = path
    # Only unconditional invocations and steps have static read protection.
    # Conditional invocations are protected by the runtime frontier scan.
    if reserve_checkpoint_inputs:
        _reserve_checkpoint_status_inputs(
            flow, workspace=workspace, flow_input=None,
            reserved_inputs=reserved,
        )
    for step in flow.steps:
        _set_flow_diagnostic(
            phase="validate-reserved-input", flow=flow.source,
            step=step.step_id,
        )
        if step.system_prompt is not None:
            path = step.system_prompt.path
            reserved[_filesystem_path_key(path)] = path
        if step.flow is not None:
            subflow_path = _resolve_subflow_path(
                step,
                workspace=workspace,
            )
            reserved[_filesystem_path_key(subflow_path)] = subflow_path
            continue

        if step.workspace_access in {"read", "write"}:
            resolve_excluded_paths(
                workspace,
                tuple(
                    dict.fromkeys(
                        (
                            *flow.excluded_paths,
                            *step.excluded_paths,
                        )
                    )
                ),
            )

        if step.python_script is not None or step.output_validator is not None:
            config = step.python_script or step.output_validator
            if not (config is not None):
                raise AssertionError("Runtime invariant failed: config is not None")
            bootstrap = Path(config["_bootstrap"])
            if bootstrap.is_relative_to(workspace):
                reserved[_filesystem_path_key(bootstrap)] = bootstrap
            source = Path(config["_script"])
            reserved[_filesystem_path_key(source)] = source
            lexical = config.get("_interpreter_lexical")
            if lexical:
                path = Path(lexical)
                reserved[_filesystem_path_key(path)] = path
            executable = Path(config["_interpreter"])
            if executable.is_relative_to(workspace):
                reserved[_filesystem_path_key(executable)] = executable
            if step.output_schema_path is not None:
                path = step.output_schema_path
                reserved[_filesystem_path_key(path)] = path
            if step.python_script is not None:
                continue
        if step.skill_script is not None or step.skill_context_inventory is not None:
            if step.output_schema_path is not None:
                reserved[_filesystem_path_key(step.output_schema_path)] = step.output_schema_path
            config_path = _workspace_local_config_path(step, workspace=workspace, flow_dir=flow_dir)
            if config_path is not None:
                reserved[_filesystem_path_key(config_path)] = config_path
            continue
        if step.json_operation is not None or step.filesystem_operation is not None:
            continue
        if step.output_schema_path is not None:
            reserved[_filesystem_path_key(step.output_schema_path)] = step.output_schema_path
        if not (step.prompt_file is not None):
            raise AssertionError("Runtime invariant failed: step.prompt_file is not None")
        prompt_path = _flow_resource_path(
            step.flow_root or workspace,
            step.prompt_file,
            purpose=f"Prompt file for step {step.step_id!r}",
            must_exist=True,
        )
        reserved[_filesystem_path_key(prompt_path)] = prompt_path
        if step.conversation_final_prompt_file is not None:
            final_prompt_path = _flow_resource_path(
                step.flow_root or workspace,
                step.conversation_final_prompt_file,
                purpose=(
                    f"Finale Conversation-Prompt file for step "
                    f"{step.step_id!r}"
                ),
                must_exist=True,
            )
            reserved[_filesystem_path_key(final_prompt_path)] = final_prompt_path

        for context_path in _contexts_for_step(
            step,
            workspace=workspace,
        ):
            reserved[_filesystem_path_key(context_path)] = context_path

        config_path = _workspace_local_config_path(
            step,
            workspace=workspace,
            flow_dir=flow_dir,
        )
        if config_path is not None:
            reserved[_filesystem_path_key(config_path)] = config_path
    return reserved


def _string(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string.")
    return value


def _expand_global_input_vars(
    value: Any,
    *,
    variables: dict[str, str],
    field: str,
) -> Any:
    """Expand static flow-level variables inside subflow inputs at load time.

    Nested values are traversed without changing their TOML types. Dynamic
    item/input/step expressions remain untouched for normal runtime rendering.
    Only the declaring flow's [vars] table is used, not a child's globals.
    """
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in variables:
                raise ValueError(
                    f"{field} references unknown global variable {name!r}."
                )
            return variables[name]

        rendered = _GLOBAL_INPUT_EXPR.sub(replace, value)
        # Reject remaining var-like placeholders, including malformed forms
        # such as ${var .name}, ${var[name]}, or ${ var.name }. Also reject
        # nested references introduced by a global variable's own value.
        # Other dynamic expression families remain available to the runner.
        if _GLOBAL_INPUT_START_EXPR.search(rendered):
            raise ValueError(
                f"{field} contains an invalid or nested "
                "global variable reference."
            )
        return rendered
    if isinstance(value, list):
        return [
            _expand_global_input_vars(item, variables=variables, field=field)
            for item in value
        ]
    if isinstance(value, dict):
        return {
            key: _expand_global_input_vars(
                item, variables=variables, field=f"{field}.{key}",
            )
            for key, item in value.items()
        }
    return value


def _iter_string_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            result.extend(_iter_string_values(item))
        return result
    if isinstance(value, dict):
        result: list[str] = []
        for item in value.values():
            result.extend(_iter_string_values(item))
        return result
    if isinstance(value, (bool, int, float)):
        return []
    raise ValueError(
        "Subflow input supports only TOML strings, numbers, booleans, "
        "Listen und Tabellen."
    )


def _validate_input_references(
    values: list[str],
    *,
    declared_inputs: tuple[str, ...],
    field: str,
) -> None:
    declared = set(declared_inputs)
    for value in values:
        for match in _INPUT_EXPR.finditer(value):
            path = match.group(1)
            if path is None:
                continue
            root = path.split(".", 1)[0]
            if root not in declared:
                raise ValueError(
                    f"{field} references undeclared flow input {root!r}."
                )


def _path_list(value: Any, *, field: str) -> tuple[Path, ...]:
    if value is None:
        return ()
    raw_values = value if isinstance(value, list) else [value]
    if not raw_values or not all(
        isinstance(item, str) and item.strip()
        for item in raw_values
    ):
        raise ValueError(
            f"{field} must be a nonempty string or a list "
            "of nonempty strings."
        )
    values = tuple(item.strip() for item in raw_values)
    if len(values) != len(set(values)):
        raise ValueError(f"{field} must not contain duplicate paths.")
    if any(_ITEM_EXPR.search(item) for item in values):
        raise ValueError(
            f"{field} must not be parameterized from foreach data."
        )
    return tuple(Path(item) for item in values)



# Conditions are structured data; no expression evaluation or implicit truthiness.
_WHEN_REF = re.compile(
    r"(?:steps\.(?P<step>[A-Za-z_][A-Za-z0-9_-]*)\."
    r"(?P<kind>status|output)(?P<field>(?:\.[A-Za-z_][A-Za-z0-9_-]*)*)"
    r"|(?P<input>input\.[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*)"
    r"|(?P<item>item(?:\.[A-Za-z_][A-Za-z0-9_-]*)*)"
    r"|(?P<iteration>iteration\.id))\Z"
)
_WHEN_UNKNOWN = object()
_WHEN_MISSING = object()
# A completed step always has a logical root output, even when its value
# cannot be reconstructed from a run-start checkpoint.
_WHEN_PRESENT_UNKNOWN = object()
_WHEN_NO_ITEM = object()


class _WhenMissingReferenceError(ValueError):
    """A condition reference is unavailable while evaluating a when clause."""


def _validate_when(
    condition: Any,
    *,
    prior_ids: set[str],
    inputs: set[str],
    foreach: bool,
    label: str,
    depth: int = 0,
) -> dict[str, Any] | None:
    if condition is None:
        return None
    if depth > 6 or not isinstance(condition, dict):
        raise ValueError(f"{label} requires a when table (maximum depth 6).")
    if len(condition) == 1 and ("all" in condition or "any" in condition):
        op = "all" if "all" in condition else "any"
        parts = condition[op]
        if not isinstance(parts, list) or not 1 <= len(parts) <= 16:
            raise ValueError(f"{label}.{op} requires 1 to 16 conditions.")
        return {op: [
            _validate_when(
                part, prior_ids=prior_ids, inputs=inputs,
                foreach=foreach, label=f"{label}.{op}", depth=depth + 1,
            )
            for part in parts
        ]}
    if set(condition) - {"ref", "eq", "neq", "in", "exists"}:
        raise ValueError(f"{label} contains unknown keys.")
    ops = [op for op in ("eq", "neq", "in", "exists") if op in condition]
    if len(ops) != 1 or "ref" not in condition:
        raise ValueError(f"{label} requires ref and exactly one operator.")
    ref = condition["ref"]
    match = _WHEN_REF.fullmatch(ref) if isinstance(ref, str) else None
    if match is None or (match.group("kind") == "status" and match.group("field")):
        raise ValueError(f"{label}.ref is invalid: {ref!r}.")
    if match.group("step") and match.group("step") not in prior_ids:
        raise ValueError(f"{label} may only reference previous steps.")
    if match.group("input") and match.group("input").split(".")[1] not in inputs:
        raise ValueError(f"{label} references an unknown flow input.")
    if (match.group("item") or match.group("iteration")) and not foreach:
        raise ValueError(f"{label} requires foreach for item/iteration.id.")
    op = ops[0]
    value = condition[op]
    if op == "exists":
        if type(value) is not bool:
            raise ValueError(f"{label}.exists must be boolean.")
    elif op == "in":
        if (not isinstance(value, list) or not 1 <= len(value) <= 100
                or any(type(v) not in (str, int, float, bool) for v in value)):
            raise ValueError(f"{label}.in requires 1 to 100 scalar values.")
    elif type(value) not in (str, int, float, bool):
        raise ValueError(f"{label}.{op} requires a scalar value.")
    return {"ref": ref, op: value}


def _when_uses_item(condition: dict[str, Any] | None) -> bool:
    if condition is None:
        return False
    if "all" in condition or "any" in condition:
        return any(_when_uses_item(part) for part in
                   condition.get("all", condition.get("any", [])))
    return condition["ref"].startswith(("item", "iteration."))


def _when_ref_value(
    ref: str, *, outputs: dict[str, str], statuses: dict[str, str],
    flow_input: dict[str, Any], item: Any, iteration_id: str | None,
    allow_unknown: bool, output_json: dict[str, bool] | None = None,
) -> Any:
    match = _WHEN_REF.fullmatch(ref)
    if not (match is not None):
        raise AssertionError("Runtime invariant failed: match is not None")
    if match.group("step"):
        source = match.group("step")
        if match.group("kind") == "status":
            return statuses.get(source, _WHEN_UNKNOWN if allow_unknown else _WHEN_MISSING)
        if source not in outputs:
            status = statuses.get(source)
            if allow_unknown and status == "completed":
                # Only root presence is proven. Nested fields and comparisons
                # depend on the unknown value and must remain unresolved.
                return (_WHEN_PRESENT_UNKNOWN if not match.group("field")
                        else _WHEN_UNKNOWN)
            if allow_unknown and status != "skipped":
                return _WHEN_UNKNOWN
            return _WHEN_MISSING
        value: Any = outputs[source]
        segments = match.group("field").lstrip(".").split(".") if match.group("field") else []
        # A JSON root scalar must be compared using its parsed type.
        # Plain text outputs retain their original string representation.
        if segments or (output_json is not None and output_json.get(source, False)):
            value = _parse_structured_output(value, step_id=source)
    elif match.group("input"):
        value = flow_input
        segments = ref.split(".")[1:]
    elif match.group("iteration"):
        if iteration_id is None and allow_unknown:
            return _WHEN_UNKNOWN
        return iteration_id
    else:
        if item is _WHEN_NO_ITEM:
            return _WHEN_UNKNOWN if allow_unknown else _WHEN_MISSING
        value = item
        segments = ref.split(".")[1:] if ref != "item" else []
    for segment in segments:
        if not isinstance(value, dict) or segment not in value:
            return _WHEN_MISSING
        value = value[segment]
    return value


def _evaluate_when(
    condition: dict[str, Any] | None, *,
    outputs: dict[str, str], statuses: dict[str, str],
    flow_input: dict[str, Any], item: Any = _WHEN_NO_ITEM,
    iteration_id: str | None = None, allow_unknown: bool = False,
    output_json: dict[str, bool] | None = None,
) -> bool | None:
    if condition is None:
        return True
    if "all" in condition or "any" in condition:
        op = "all" if "all" in condition else "any"
        unknown = False
        for part in condition[op]:
            try:
                result = _evaluate_when(
                    part, outputs=outputs, statuses=statuses,
                    flow_input=flow_input, item=item, iteration_id=iteration_id,
                    allow_unknown=allow_unknown,
                    output_json=output_json,
                )
            except _WhenMissingReferenceError:
                # An earlier item-dependent condition may still short-circuit
                # this group. Defer the missing reference to each iteration.
                if allow_unknown and unknown:
                    return None
                raise
            if op == "all" and result is False:
                return False
            if op == "any" and result is True:
                return True
            unknown = unknown or result is None
        if unknown:
            return None
        return op == "all"
    ref = condition["ref"]
    value = _when_ref_value(
        ref, outputs=outputs, statuses=statuses,
        flow_input=flow_input, item=item, iteration_id=iteration_id,
        allow_unknown=allow_unknown, output_json=output_json,
    )
    if value is _WHEN_UNKNOWN:
        return None
    if "exists" in condition:
        return (value is not _WHEN_MISSING) == condition["exists"]
    if value is _WHEN_PRESENT_UNKNOWN:
        if allow_unknown:
            return None
        raise _WhenMissingReferenceError(
            f"when reference {ref!r} has no available value yet."
        )
    if value is _WHEN_MISSING:
        raise _WhenMissingReferenceError(
            f"when reference {ref!r} is unavailable; "
            "use exists or guard dependent steps with when."
        )
    def equal(left: Any, right: Any) -> bool:
        if isinstance(left, (_JsonNumber, float)) or isinstance(right, (_JsonNumber, float)):
            if type(left) is bool or type(right) is bool:
                return False
            if not (isinstance(left, (_JsonNumber, int, float)) and
                    isinstance(right, (_JsonNumber, int, float))):
                return False
            try:
                return Decimal(str(left)) == Decimal(str(right))
            except InvalidOperation:
                return False
        return type(left) is type(right) and left == right
    if "eq" in condition:
        return equal(value, condition["eq"])
    if "neq" in condition:
        return not equal(value, condition["neq"])
    return any(equal(value, part) for part in condition["in"])


def _load_flow_system_prompt(
    values: dict[str, Any], *, workspace: Path, label: str,
) -> FlowSystemPrompt | None:
    raw = values.get("system_prompt_file")
    if raw is None:
        if "system_prompt_mode" in values:
            raise ValueError(f"{label}.system_prompt_mode requires system_prompt_file.")
        return None
    if (not isinstance(raw, str) or not raw.strip() or raw != raw.strip()
            or "${" in raw or "{{" in raw or "\x00" in raw or ":" in raw
            or raw.startswith("~")):
        raise ValueError(f"{label}.system_prompt_file must be a static workspace-relative path.")
    mode = values.get("system_prompt_mode", "replace")
    if mode not in ("replace", "append"):
        raise ValueError(f"{label}.system_prompt_mode must be replace or append.")
    path = Path(raw)
    windows = PureWindowsPath(raw)
    if path.is_absolute() or windows.drive or windows.root or ".." in path.parts or ".." in windows.parts:
        raise ValueError(f"{label}.system_prompt_file must be a static workspace-relative path.")
    current = workspace
    for part in path.parts:
        current = current / part
        if path_entry_is_symlink_or_reparse(current):
            raise ValueError(f"{label}.system_prompt_file contains a symlink or reparse point.")
    try:
        _, resolved, content, _ = _prepare_llm_input_file(
            workspace, path, purpose="System prompt file",
            max_input_bytes=MAX_SYSTEM_PROMPT_BYTES,
        )
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label}.system_prompt_file is invalid: {exc}") from exc
    if not content.strip() or "\x00" in content:
        raise ValueError(f"{label}.system_prompt_file must be nonempty UTF-8 text.")
    # Frozen at flow load. No template evaluation or interpolation.
    return FlowSystemPrompt(resolved, mode, content)


def _extend_system_prompt(
    inherited: tuple[tuple[str, str], ...], spec: FlowSystemPrompt | None,
) -> tuple[tuple[str, str], ...]:
    if spec is None:
        return inherited
    if spec.mode == "replace":
        return ((spec.mode, spec.text),)
    return (*inherited, (spec.mode, spec.text))


def _parse_flow_root(values: dict[str, Any]) -> tuple[Any, ...]:
    """Validate top-level TOML options independently from step parsing."""
    allowed_root = {
        "checkpoint",
        "limits",
        "version",
        "config",
        "model",
        "steps",
        "exclude_paths",
        "vars",
        "retry",
        "inputs",
        "input_defaults",
        "result",
        "result_fallback",
        "system_prompt_file",
        "system_prompt_mode",
    }
    unknown_root = set(values) - allowed_root
    if unknown_root:
        raise ValueError(
            "Unknown flow keys: "
            + ", ".join(sorted(unknown_root))
        )
    if values.get("version") != 1:
        raise ValueError("Flow file requires version = 1.")

    raw_inputs = values.get("inputs", [])
    if (
        not isinstance(raw_inputs, list)
        or not all(isinstance(value, str) and value.strip() for value in raw_inputs)
    ):
        raise ValueError("inputs must be a list of nonempty names.")
    inputs = tuple(value.strip() for value in raw_inputs)
    if len(inputs) != len(set(inputs)):
        raise ValueError("inputs must not contain duplicate names.")
    for name in inputs:
        if _STEP_ID.fullmatch(name) is None:
            raise ValueError(
                f"Invalid flow input {name!r}; allowed characters are ASCII letters, "
                "digits, '_' and '-', and the name must begin with a letter "
                "or '_'."
            )

    result_value = values.get("result")
    result_selector = (
        _string(result_value, field="result")
        if result_value is not None
        else None
    )

    fallback_value = values.get("result_fallback")
    fallback_selector = (
        _string(fallback_value, field="result_fallback")
        if fallback_value is not None else None
    )
    if fallback_selector is not None and result_selector is None:
        raise ValueError("result_fallback requires result.")

    global_config_value = values.get("config")
    global_config = (
        Path(_string(global_config_value, field="config"))
        if global_config_value is not None
        else None
    )
    global_model_value = values.get("model")
    global_model = (
        _string(global_model_value, field="model")
        if global_model_value is not None
        else None
    )

    allowed_retry = {
        "max_attempts",
        "initial_delay_seconds",
        "backoff_multiplier",
        "max_delay_seconds",
    }
    raw_global_retry = values.get("retry")
    global_retry_policy: ModelRetryPolicy | None = None
    if raw_global_retry is not None:
        if not isinstance(raw_global_retry, dict):
            raise ValueError("retry must be a table.")
        unknown_retry = set(raw_global_retry) - allowed_retry
        if unknown_retry:
            raise ValueError(
                "retry contains unknown keys: "
                + ", ".join(sorted(unknown_retry))
            )
        global_retry_policy = ModelRetryPolicy(
            max_attempts=raw_global_retry.get("max_attempts", 1),
            initial_delay_seconds=raw_global_retry.get(
                "initial_delay_seconds",
                1.0,
            ),
            backoff_multiplier=raw_global_retry.get(
                "backoff_multiplier",
                2.0,
            ),
            max_delay_seconds=raw_global_retry.get(
                "max_delay_seconds",
                10.0,
            ),
        )

    limits_options = values.get("limits", {})
    if (not isinstance(limits_options, dict)
            or set(limits_options) - {"max_foreach_items"}):
        raise ValueError("limits supports only max_foreach_items.")
    max_foreach_items = limits_options.get(
        "max_foreach_items", MAX_FOREACH_ITEMS,
    )
    if (type(max_foreach_items) is not int
            or not 1 <= max_foreach_items <= MAX_CONFIGURED_FOREACH_ITEMS):
        raise ValueError(
            "limits.max_foreach_items must be an integer from 1 to "
            f"{MAX_CONFIGURED_FOREACH_ITEMS}."
        )

    checkpoint_options = values.get("checkpoint", {})
    if (not isinstance(checkpoint_options, dict)
            or set(checkpoint_options) - {"max_snapshot_bytes", "max_candidates", "retain_intermediate", "preserve_steps"}):
        raise ValueError(
            "checkpoint supports only max_snapshot_bytes, max_candidates, retain_intermediate and preserve_steps."
        )
    max_snapshot_bytes = checkpoint_options.get(
        "max_snapshot_bytes", MAX_DYNAMIC_CHECKPOINT_TOTAL_BYTES,
    )
    if (type(max_snapshot_bytes) is not int
            or not MAX_DYNAMIC_CHECKPOINT_TOTAL_BYTES <= max_snapshot_bytes <= 1_000_000_000):
        raise ValueError(
            "checkpoint.max_snapshot_bytes must be between 200000000 and 1000000000."
        )

    max_candidates = checkpoint_options.get(
        "max_candidates", MAX_DYNAMIC_CHECKPOINT_CANDIDATES,
    )
    if (type(max_candidates) is not int
            or not MAX_DYNAMIC_CHECKPOINT_CANDIDATES <= max_candidates <= 200_000):
        raise ValueError(
            "checkpoint.max_candidates must be between 20000 and 200000."
        )

    retain_intermediate = checkpoint_options.get("retain_intermediate", True)
    if type(retain_intermediate) is not bool:
        raise ValueError("checkpoint.retain_intermediate must be boolean.")
    preserve_steps = checkpoint_options.get("preserve_steps", [])
    if (not isinstance(preserve_steps, list)
            or any(not isinstance(v, str) or _STEP_ID.fullmatch(v) is None
                   for v in preserve_steps)
            or len(set(preserve_steps)) != len(preserve_steps)):
        raise ValueError("checkpoint.preserve_steps must be unique step IDs.")
    if not retain_intermediate and result_selector is None:
        raise ValueError("checkpoint.retain_intermediate=false requires a flow result.")

    raw_global_vars = values.get("vars", {})
    if not isinstance(raw_global_vars, dict):
        raise ValueError("vars must be a table.")
    global_variables: dict[str, str] = {}
    for name, value in raw_global_vars.items():
        if not isinstance(name, str) or _STEP_ID.fullmatch(name) is None:
            raise ValueError(
                f"Invalid global variable name {name!r}; allowed characters are "
                "ASCII letters, digits, '_' and '-', and the name must begin with "
                "a letter or '_'."
            )
        if not isinstance(value, str):
            raise ValueError("vars may contain only string-to-string values.")
        if _DYNAMIC_VALUE_EXPR.search(value):
            raise ValueError(
                f"Global variable {name!r} must not contain dynamic "
                "flow placeholders."
            )
        global_variables[name] = value

    excluded_paths = _path_list(
        values.get("exclude_paths"),
        field="exclude_paths",
    )

    raw_steps = values.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError(
            "Flow file requires at least one [[steps]] entry."
        )
    if len(raw_steps) > MAX_FLOW_STEPS:
        raise ValueError(
            f"Flow contains more than {MAX_FLOW_STEPS} steps."
        )

    return (inputs, result_selector, fallback_selector, global_config, global_model, global_retry_policy, global_variables, excluded_paths, raw_steps, allowed_retry, max_snapshot_bytes, max_candidates, retain_intermediate, tuple(preserve_steps), max_foreach_items)


def load_flow(path: Path, *, workspace: Path, flow_root: Path | None = None) -> FlowDefinition:
    workspace = workspace.expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError(f"Workspace directory does not exist: {workspace}")

    if flow_root is not None:
        flow_root = Path(flow_root).expanduser()
        if path_entry_is_symlink_or_reparse(flow_root):
            raise ValueError("Flow root must not be a symlink or reparse point.")
        flow_root = flow_root.resolve(strict=True)
        if not flow_root.is_dir():
            raise ValueError("Flow root must be a directory.")
    resource_root = flow_root or workspace
    source = _flow_source(workspace, path, flow_root=flow_root)
    try:
        with source.open("rb") as handle:
            raw_flow = handle.read(MAX_FLOW_FILE_BYTES + 1)
        if len(raw_flow) > MAX_FLOW_FILE_BYTES:
            raise ValueError(
                f"Flow file exceeds the limit of "
                f"{MAX_FLOW_FILE_BYTES} Bytes."
            )
        values = tomllib.loads(raw_flow.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError("Flow file is not readable as UTF-8.") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            f"Flow file contains invalid TOML: {exc}"
        ) from exc
    except OSError as exc:
        raise ValueError(
            f"Flow file could not be read: {exc}"
        ) from exc

    (
        inputs,
        result_selector,
        fallback_selector,
        global_config,
        global_model,
        global_retry_policy,
        global_variables,
        excluded_paths,
        raw_steps,
        allowed_retry,
        max_snapshot_bytes,
        max_candidates,
        retain_intermediate,
        checkpoint_preserve_steps,
        max_foreach_items,
    ) = _parse_flow_root(values)
    input_defaults = invocation.validate_defaults(inputs, values.get("input_defaults", {}))
    flow_system_prompt = _load_flow_system_prompt(values, workspace=resource_root, label="flow")

    steps: list[FlowStep] = []
    known_ids: set[str] = set()
    allowed_step = {
        "id",
        "config",
        "model",
        "prompt_file",
        "system_prompt_file",
        "system_prompt_mode",
        "context_file",
        "add_file_context",
        "add_web_context",
        "output",
        "overwrite_output",
        "ai_label",
        "ai_label_position",
        "workspace_access",
        "with_data",
        "with_mcp",
        "exclude_paths",
        "retry",
        "response_format",
        "output_schema",
        "output_schema_enums",
        "output_validator",
        "json_restart_attempts",
        "approve_tools",
        "tool_policy",
        "skills",
        "skill_resources",
        "vars",
        "foreach",
        "conversation_items",
        "conversation_final_prompt_file",
        "iteration_id",
        "json_inputs",
        "json_operation",
        "filesystem_operation",
        "python_script",
        "skill_script",
        "skill_context_inventory",
        "flow",
        "input",
        "when",
    }

    for index, raw in enumerate(raw_steps, start=1):
        if not isinstance(raw, dict):
            raise ValueError(
                f"Flow step {index} must be a table."
            )
        unknown = set(raw) - allowed_step
        if unknown:
            raise ValueError(
                f"Flow step {index} contains unknown keys: "
                + ", ".join(sorted(unknown))
            )

        step_id = _string(
            raw.get("id"),
            field=f"steps[{index}].id",
        )
        if not _STEP_ID.fullmatch(step_id):
            raise ValueError(
                f"Invalid step ID {step_id!r}; allowed characters are "
                "ASCII letters, digits, '_' and '-'."
            )
        if step_id in known_ids:
            raise ValueError(f"Duplicate step ID: {step_id!r}.")
        known_ids.add(step_id)
        when = _validate_when(
            raw.get("when"), prior_ids=known_ids - {step_id},
            inputs=set(inputs), foreach=raw.get("foreach") is not None,
            label=f"steps[{index}].when",
        )

        flow_value = raw.get("flow")
        child_flow = (
            Path(_string(flow_value, field=f"steps[{index}].flow"))
            if flow_value is not None
            else None
        )
        if child_flow is not None and _DYNAMIC_VALUE_EXPR.search(str(child_flow)):
            raise ValueError(
                f"steps[{index}].flow must be a static path and must "
                "not contain dynamic flow placeholders."
            )
        prompt_value = raw.get("prompt_file")
        skills = validate_skill_names(raw.get("skills", []), field=f"steps[{index}].skills")
        if len(skills) > 8:
            raise ValueError(f"steps[{index}].skills permits at most 8 active skills.")
        skill_resources = validate_skill_resources(raw.get("skill_resources", {}), skills)
        if "skill_resources" in raw and (prompt_value is None or child_flow is not None or any(
                raw.get(name) is not None for name in (
                    "python_script", "json_operation", "filesystem_operation", "skill_script", "skill_context_inventory"
                ))):
            raise ValueError("skill_resources can only be configured on LLM steps.")
        if "skills" in raw and (child_flow is not None or any(
            raw.get(name) is not None for name in ("python_script", "json_operation", "filesystem_operation", "skill_script", "skill_context_inventory")
        )):
            raise ValueError("skills can only be configured on LLM steps, not deterministic or subflow steps.")
        if {"system_prompt_file", "system_prompt_mode"} & raw.keys() and any(
            raw.get(name) is not None
            for name in ("python_script", "json_operation", "filesystem_operation", "skill_script", "skill_context_inventory")
        ):
            raise ValueError("Deterministic steps cannot configure a system_prompt_file or system_prompt_mode.")
        step_system_prompt = _load_flow_system_prompt(
            raw, workspace=resource_root, label=f"steps[{index}]",
        )
        raw_skill_script = raw.get("skill_script")
        raw_skill_inventory = raw.get("skill_context_inventory")
        if raw_skill_script is not None or raw_skill_inventory is not None:
            if sum(raw.get(key) is not None for key in ("skill_script", "skill_context_inventory",
                    "python_script", "filesystem_operation", "json_operation", "flow", "prompt_file")) != 1:
                raise ValueError("A native skill step cannot combine other execution kinds.")
            forbidden = {"model", "skills", "with_mcp", "with_data", "workspace_access",
                         "tool_policy", "vars", "retry", "exclude_paths",
                         "conversation_items", "conversation_final_prompt_file", "context_file",
                         "add_file_context", "add_web_context", "json_restart_attempts",
                         "output_schema_enums", "input"}
            if forbidden & set(raw):
                raise ValueError("Native skill steps cannot configure model or tool access.")
            if "output" not in raw:
                raise ValueError("Native skill steps require an output file.")
            if raw_skill_inventory is not None:
                if "approve_tools" in raw:
                    raise ValueError("skill_context_inventory cannot configure approvals.")
                raw_skill_inventory = validate_inventory(raw_skill_inventory)
                if raw.get("overwrite_output") is not True or raw.get("foreach") is not None or "json_inputs" in raw:
                    raise ValueError("skill_context_inventory requires overwrite_output=true and no foreach/json_inputs.")
            else:
                raw_skill_script = validate_script(raw_skill_script)
                # Reuse the standard Flow expression contract; no dynamic skill, script, input name or runtime.
                templates = list(raw_skill_script.get("args", []))
                for entry in raw_skill_script.get("inputs", []):
                    templates.extend(entry[key] for key in ("context_file", "text") if key in entry)
                _validate_input_references(templates, declared_inputs=inputs, field=f"steps[{index}].skill_script")
                for template in templates:
                    if "${" in _DYNAMIC_VALUE_EXPR.sub("", template):
                        raise ValueError("Unsupported skill_script placeholder.")
                    for match in _DYNAMIC_VALUE_EXPR.finditer(template):
                        if match.group(0).startswith(("${conversation", "${previous_output")):
                            raise ValueError("Native skill steps cannot use conversation or previous_output.")
                        if match.group(0).startswith(("${item", "${iteration")) and raw.get("foreach") is None:
                            raise ValueError("Skill script item placeholders require foreach.")
                        source_id = match.group("step_output_id")
                        if source_id is not None and source_id not in known_ids - {step_id}:
                            raise ValueError("Native skill step must reference only previous outputs.")
        raw_python_script = raw.get("python_script")
        if raw_python_script is not None:
            if (not isinstance(raw_python_script, dict)
                    or set(raw_python_script) - {"path", "interpreter", "args", "timeout_seconds"}
                    or not isinstance(raw_python_script.get("path"), str)
                    or not raw_python_script["path"].strip()):
                raise ValueError("python_script requires a path and optional interpreter, args, timeout_seconds.")
            for key in ("path", "interpreter"):
                val = raw_python_script.get(key)
                if val is not None and (not isinstance(val, str) or not val.strip() or "${" in val):
                    raise ValueError(f"python_script.{key} must be a static nonempty string.")
            args = raw_python_script.get("args", [])
            if (not isinstance(args, list) or len(args) > 64
                    or any(not isinstance(v, str) or "${" in v or "\x00" in v for v in args)):
                raise ValueError("python_script.args must be a list of static strings.")
            timeout = raw_python_script.get("timeout_seconds", 300)
            if type(timeout) not in (int, float) or not 1 <= timeout <= 3600:
                raise ValueError("python_script.timeout_seconds must be in [1, 3600].")
            forbidden = {
                "config", "model", "prompt_file", "flow", "filesystem_operation",
                "json_operation", "with_mcp", "with_data", "workspace_access",
                "approve_tools", "tool_policy", "vars", "retry", "exclude_paths",
                "conversation_items", "conversation_final_prompt_file",
                "context_file", "add_file_context", "add_web_context",
                "json_restart_attempts", "output_schema_enums", "input",
            }
            if forbidden & set(raw):
                raise ValueError("python_script cannot combine model or tool configuration.")
            if "output" not in raw:
                raise ValueError("python_script requires an output checkpoint.")
            raw_python_script = prepare_script_config(workspace, dict(raw_python_script), flow_root=flow_root)
        raw_filesystem_operation = raw.get("filesystem_operation")
        if raw_filesystem_operation is not None:
            op = raw_filesystem_operation
            if not isinstance(op, dict) or set(op) - {"kind", "directory", "recursive", "extensions", "exclude_names", "max_entries", "stable_slugs", "paths", "expected_status", "expected_source_path", "release_source_on_miss", "source_path", "path", "target_chars", "max_sections", "always_sections"} or op.get("kind") not in {"inventory", "checkpoint_status", "markdown_sections", "assert_file"} or (op.get("kind") == "inventory" and not isinstance(op.get("directory"), str)):
                raise ValueError("filesystem_operation requires kind=inventory and directory.")
            if op["kind"] == "assert_file":
                if set(op) != {"kind", "path"} or not isinstance(op["path"], str) or not op["path"].strip():
                    raise ValueError("assert_file requires exactly one nonempty path.")
                if raw.get("overwrite_output") is not True:
                    raise ValueError("assert_file requires overwrite_output=true for fresh validation.")
            if op["kind"] == "markdown_sections":
                if not isinstance(op.get("source_path"), str) or not op["source_path"]:
                    raise ValueError("markdown_sections.source_path is missing.")
                if set(op) - {"kind", "source_path", "target_chars", "max_sections", "always_sections"}:
                    raise ValueError("markdown_sections permits only source_path, target_chars, max_sections.")
                if type(op.get("target_chars", 30000)) is not int or not 4000 <= op.get("target_chars", 30000) <= 100000:
                    raise ValueError("markdown_sections.target_chars must be between 4000 and 100000.")
                if type(op.get("max_sections", 32)) is not int or not 1 <= op.get("max_sections", 32) <= 512:
                    raise ValueError("markdown_sections.max_sections must be between 1 and 512.")
                if type(op.get("always_sections", False)) is not bool:
                    raise ValueError("markdown_sections.always_sections must be boolean.")
            if op["kind"] == "checkpoint_status":
                if (not isinstance(op.get("paths"), list) or not 1 <= len(op["paths"]) <= 16
                        or any(not isinstance(p, str) or not p.strip() for p in op["paths"])):
                    raise ValueError("checkpoint_status.paths requires 1 to 16 paths.")
                if not isinstance(op.get("expected_status"), str) or not op["expected_status"]:
                    raise ValueError("checkpoint_status.expected_status is missing.")
                if not isinstance(op.get("expected_source_path"), str) or not op["expected_source_path"]:
                    raise ValueError("checkpoint_status.expected_source_path is missing.")
                if set(op) & {"directory", "recursive", "extensions", "exclude_names", "max_entries", "stable_slugs"}:
                    raise ValueError("checkpoint_status does not support inventory options.")
                if "release_source_on_miss" in op:
                    if (op["release_source_on_miss"] is not True
                            or index != 1 or when is not None):
                        raise ValueError(
                            "release_source_on_miss=true is allowed only in the first "
                            "unconditional flow step."
                        )
            if type(op.get("stable_slugs", False)) is not bool:
                raise ValueError("filesystem_operation.stable_slugs must be boolean.")
            if type(op.get("recursive", False)) is not bool:
                raise ValueError("filesystem_operation.recursive must be boolean.")
            for key in ("extensions", "exclude_names"):
                if not isinstance(op.get(key, []), list) or any(not isinstance(x, str) for x in op.get(key, [])):
                    raise ValueError(f"filesystem_operation.{key} must be a list of strings.")
            if any(not x.startswith(".") or len(x) < 2 or "/" in x or chr(92) in x for x in op.get("extensions", [])):
                raise ValueError("filesystem_operation.extensions contains invalid extensions.")
            if any(not x or x in {".", ".."} or "/" in x or chr(92) in x for x in op.get("exclude_names", [])):
                raise ValueError("filesystem_operation.exclude_names contains invalid names.")
            limit = op.get("max_entries", MAX_INVENTORY_ENTRIES)
            if type(limit) is not int or not 1 <= limit <= MAX_INVENTORY_ENTRIES:
                raise ValueError("filesystem_operation.max_entries is invalid.")
            if child_flow is not None or prompt_value is not None or raw.get("json_operation") is not None:
                raise ValueError("filesystem_operation cannot be combined with flow, prompt_file or json_operation.")
            if raw.get("foreach") is not None or "output" not in raw:
                raise ValueError("filesystem_operation requires output without foreach.")
            if op["kind"] == "checkpoint_status" and raw.get("overwrite_output") is not True:
                raise ValueError("checkpoint_status requires overwrite_output=true for current checks.")
            forbidden = {"config", "model", "context_file", "add_file_context", "add_web_context", "workspace_access", "with_data", "with_mcp", "retry", "approve_tools", "tool_policy", "vars", "conversation_items", "conversation_final_prompt_file", "exclude_paths", "json_inputs", "input"}
            if forbidden & set(raw):
                raise ValueError("filesystem_operation must not set model or tool options.")
        if raw_filesystem_operation is not None:
            # Expand declared static root [vars] before directory validation.
            raw_filesystem_operation = dict(raw_filesystem_operation)
            directory_template = raw_filesystem_operation.get("directory", "")
            checkpoint_templates = raw_filesystem_operation.get("paths", [])
            if raw_filesystem_operation["kind"] == "checkpoint_status":
                checkpoint_templates = [*checkpoint_templates, raw_filesystem_operation["expected_source_path"]]
            elif raw_filesystem_operation["kind"] == "markdown_sections":
                checkpoint_templates = [raw_filesystem_operation["source_path"]]
            else:
                checkpoint_templates = [directory_template]
            def replace_inventory_var(match: re.Match[str]) -> str:
                name = match.group(1)
                if name not in global_variables:
                    raise ValueError(
                        f"Unknown inventory variable {name!r} in "
                        f"steps[{index}].filesystem_operation.directory."
                    )
                return global_variables[name]
            directory_template = re.sub(
                r"\$\{var\.([A-Za-z_][A-Za-z0-9_-]*)\}",
                replace_inventory_var, directory_template,
            )
            if raw_filesystem_operation["kind"] == "inventory":
                raw_filesystem_operation["directory"] = directory_template
            elif raw_filesystem_operation["kind"] == "markdown_sections":
                raw_filesystem_operation["source_path"] = re.sub(
                    r"\$\{var\.([A-Za-z_][A-Za-z0-9_-]*)\}",
                    replace_inventory_var,
                    raw_filesystem_operation["source_path"],
                )
            elif raw_filesystem_operation["kind"] == "checkpoint_status":
                raw_filesystem_operation["paths"] = [
                    re.sub(r"\$\{var\.([A-Za-z_][A-Za-z0-9_-]*)\}", replace_inventory_var, p)
                    for p in raw_filesystem_operation["paths"]
                ]
                raw_filesystem_operation["expected_source_path"] = re.sub(
                    r"\$\{var\.([A-Za-z_][A-Za-z0-9_-]*)\}",
                    replace_inventory_var, raw_filesystem_operation["expected_source_path"],
                )
            elif raw_filesystem_operation["kind"] == "assert_file":
                raw_filesystem_operation["path"] = re.sub(
                    r"\$\{var\.([A-Za-z_][A-Za-z0-9_-]*)\}",
                    replace_inventory_var, raw_filesystem_operation["path"],
                )
            # Only static vars and declared flow inputs are supported;
            # step/item expressions cannot be resolved by _render_input_text.
            if raw_filesystem_operation["kind"] == "checkpoint_status":
                for template in [*raw_filesystem_operation["paths"], raw_filesystem_operation["expected_source_path"]]:
                    remainder = _INPUT_EXPR.sub("", template)
                    if "${" in remainder:
                        raise ValueError("checkpoint_status allows only input references.")
                    _validate_input_references([template], declared_inputs=inputs, field="checkpoint_status")
                for template in raw_filesystem_operation["paths"]:
                    literal = _INPUT_EXPR.sub("placeholder", template)
                    if (Path(literal).is_absolute() or PureWindowsPath(literal).is_absolute()
                            or PureWindowsPath(literal).drive or ".." in Path(literal).parts
                            or ".." in PureWindowsPath(literal).parts):
                        raise ValueError("checkpoint_status.paths must be workspace-relative.")
            if raw_filesystem_operation["kind"] == "assert_file":
                assert_template = raw_filesystem_operation["path"]
                assert_remainder = _INPUT_EXPR.sub("", assert_template)
                if "${" in assert_remainder:
                    raise ValueError("assert_file supports only input and variable references.")
                _validate_input_references(
                    [assert_template], declared_inputs=inputs,
                    field="assert_file.path",
                )
                literal_assert = _INPUT_EXPR.sub("placeholder", assert_template)
                windows_assert = PureWindowsPath(literal_assert)
                if (not literal_assert.strip()
                        or Path(literal_assert).is_absolute()
                        or windows_assert.is_absolute() or windows_assert.drive
                        or ".." in Path(literal_assert).parts
                        or ".." in windows_assert.parts):
                    raise ValueError("assert_file.path must be workspace-relative.")
            if raw_filesystem_operation["kind"] == "markdown_sections":
                source_template = raw_filesystem_operation["source_path"]
                remainder_source = _INPUT_EXPR.sub("", source_template)
                if "${" in remainder_source:
                    raise ValueError("markdown_sections allows only input and variable references.")
                _validate_input_references(
                    [source_template], declared_inputs=inputs,
                    field="markdown_sections.source_path",
                )
                literal_source = _INPUT_EXPR.sub("placeholder", source_template)
                windows_source = PureWindowsPath(literal_source)
                if (Path(literal_source).is_absolute() or windows_source.is_absolute()
                        or windows_source.drive or ".." in Path(literal_source).parts
                        or ".." in windows_source.parts):
                    raise ValueError("markdown_sections.source_path must be workspace-relative.")
            remainder = _INPUT_EXPR.sub("", directory_template)
            if raw_filesystem_operation["kind"] == "inventory" and "${" in remainder:
                raise ValueError("filesystem_operation.directory supports only input and variable references.")
            literal_directory = _INPUT_EXPR.sub("placeholder", directory_template)
            if raw_filesystem_operation["kind"] == "inventory" and (
                not literal_directory.strip()
                or Path(literal_directory).is_absolute()
                or any(part == ".." for part in Path(literal_directory).parts)
                or "\\0" in literal_directory
            ):
                raise ValueError("filesystem_operation.directory contains an invalid path.")
            _validate_input_references(
                [directory_template] if raw_filesystem_operation["kind"] == "inventory" else [],
                declared_inputs=inputs,
                field=f"steps[{index}].filesystem_operation.directory",
            )
        raw_json_operation = raw.get("json_operation")
        if raw_json_operation is not None:
            if (
                not isinstance(raw_json_operation, dict)
                or set(raw_json_operation) - {
                    "kind", "input", "batch_size", "max_batch_bytes", "target_fragment_bytes", "array_paths", "max_concept_bytes", "plan_kind", "expected_source_path", "expected_source_slug", "results_step", "batches_step", "max_fragment_items", "fields", "items_path", "item_id_path", "item_key_path", "mapping_path", "mapping_id_path", "mapping_alias_path", "id_prefix", "require_all_aliases", "source_field", "target_field", "output_field", "wrap_batches", "source_input", "source_path", "source_records_path", "reference_template", "distinct_path", "min_distinct", "selected_path", "references_path", "excluded_path", "source_members_path", "result_members_path", "source_status_path", "source_warnings_path", "result_status_path", "result_warnings_path", "result_id_path", "result_id_prefix", "result_id_pattern", "member_fields", "member_patterns", "result_path_field", "result_path_template", "allowed_path", "values_path", "null_policy", "on_invalid", "canonicalize_route_ids"
                }
                or raw_json_operation.get("kind") not in {"batch", "batch_routes", "batch_arrays", "flatten", "group_items", "verify_coverage", "validate_okf_plan", "build_okf_manifest", "prepare_doctrine_batches", "assemble_doctrine_plan", "prepare_outline_tasks", "assemble_section_outlines", "doctrine_taxonomy_profile", "prepare_doctrine_consolidation", "assemble_doctrine_consolidation", "json_project", "json_join_aliases", "json_validate_partition", "json_validate_allowed_values"}
                or not isinstance(raw_json_operation.get("input"), str)
                or not _STEP_ID.fullmatch(raw_json_operation["input"])
            ):
                raise ValueError(
                    f"steps[{index}].json_operation requires kind=batch|batch_routes|flatten|group_items|verify_coverage "
                    "und den Namen eines json_inputs enthalten."
                )
            if raw_json_operation["kind"] in {"prepare_doctrine_batches", "assemble_doctrine_plan", "prepare_outline_tasks", "assemble_section_outlines", "assemble_doctrine_consolidation"}:
                ref = raw_json_operation.get("results_step")
                if (not isinstance(ref, str) or not _STEP_ID.fullmatch(ref)
                        or ref not in {step.step_id for step in steps}):
                    raise ValueError("results_step must be a prior flow step.")
            if raw_json_operation["kind"] in {"assemble_doctrine_plan", "assemble_section_outlines", "assemble_doctrine_consolidation"}:
                ref = raw_json_operation.get("batches_step")
                if (not isinstance(ref, str) or not _STEP_ID.fullmatch(ref)
                        or ref not in {step.step_id for step in steps}):
                    raise ValueError("batches_step must be a prior flow step.")
            if raw_json_operation["kind"] == "assemble_section_outlines":
                for key in ("expected_source_path", "expected_source_slug"):
                    value = raw_json_operation.get(key)
                    if not isinstance(value, str) or "${" in _INPUT_EXPR.sub("", value):
                        raise ValueError(f"assemble_section_outlines.{key} requires a flow input.")
                    _validate_input_references([value], declared_inputs=inputs, field=key)
            if raw_json_operation["kind"] == "validate_okf_plan" and raw_json_operation.get("plan_kind") not in {"doctrine", "themes"}:
                raise ValueError("validate_okf_plan requires plan_kind=doctrine|themes.")
            if raw_json_operation["kind"] == "validate_okf_plan":
                if raw_json_operation["plan_kind"] == "doctrine":
                    for name in ("expected_source_path", "expected_source_slug"):
                        value = raw_json_operation.get(name)
                        if not isinstance(value, str) or not value.strip():
                            raise ValueError("validate_okf_plan requires " + name)
                        if "${" in _INPUT_EXPR.sub("", value):
                            raise ValueError(name + " allows only flow input references.")
                        _validate_input_references([value], declared_inputs=inputs, field=name)
                elif "manifests" not in raw.get("json_inputs", {}):
                    raise ValueError("Theme plan validation requires json_inputs.manifests.")
            if raw_json_operation["kind"] == "build_okf_manifest":
                expected = raw_json_operation.get("expected_source_path")
                if not isinstance(expected, str) or not expected.strip():
                    raise ValueError("build_okf_manifest requires expected_source_path.")
                if "${" in _INPUT_EXPR.sub("", expected):
                    raise ValueError("expected_source_path allows only flow input references.")
                _validate_input_references(
                    [expected], declared_inputs=inputs,
                    field="build_okf_manifest.expected_source_path",
                )
            size = raw_json_operation.get("batch_size", 5)
            max_bytes = raw_json_operation.get("max_batch_bytes", 80000)
            if (
                type(size) is not int or not 1 <= size <= 1000
                or type(max_bytes) is not int or not 1024 <= max_bytes <= 10000000
            ):
                raise ValueError("Invalid JSON batch limits.")
            fragment_target = raw_json_operation.get("target_fragment_bytes")
            if fragment_target is not None and (
                raw_json_operation["kind"] != "batch_arrays"
                or type(fragment_target) is not int
                or not 1024 <= fragment_target <= max_bytes
            ):
                raise ValueError(
                    "target_fragment_bytes requires batch_arrays "
                    "and must fit within max_batch_bytes."
                )
            max_fragment_items = raw_json_operation.get("max_fragment_items")
            if max_fragment_items is not None and (
                raw_json_operation["kind"] != "batch_arrays"
                or type(max_fragment_items) is not int
                or not 1 <= max_fragment_items <= 1000
            ):
                raise ValueError("max_fragment_items requires batch_arrays and 1..1000 entries.")
            if raw_json_operation["kind"] == "batch_arrays":
                from cli_agent.workflows.flow_json_arrays import parse_array_paths
                parse_array_paths(raw_json_operation.get("array_paths"))
            elif "array_paths" in raw_json_operation:
                raise ValueError("array_paths requires batch_arrays.")
            if (type(raw_json_operation.get("max_concept_bytes", 80000)) is not int
                    or not 1024 <= raw_json_operation.get("max_concept_bytes", 80000) <= 10000000):
                raise ValueError("Invalid max_concept_bytes.")
            required_sources = (
                {"routes", "assignments", "topics"}
                if raw_json_operation["kind"] == "group_items" else
                {"plan", "results"}
                if raw_json_operation["kind"] == "verify_coverage" else
                {"plan", "navigation"}
                if raw_json_operation["kind"] == "build_okf_manifest" else set()
            )
            if raw_json_operation["kind"] == "group_items":
                normalize = raw_json_operation.get("canonicalize_route_ids", False)
                if type(normalize) is not bool:
                    raise ValueError("group_items.canonicalize_route_ids must be boolean.")
                if normalize and "sections" not in raw.get("json_inputs", {}):
                    raise ValueError("Canonical group routes require json_inputs.sections.")
            elif "canonicalize_route_ids" in raw_json_operation:
                raise ValueError("canonicalize_route_ids is valid only for group_items.")
            if required_sources and (raw_json_operation["input"] != ("plan" if raw_json_operation["kind"] == "build_okf_manifest" else sorted(required_sources)[0])
                                     or not required_sources <= set(raw.get("json_inputs", {}))):
                raise ValueError("JSON grouping operation requires the specified json_inputs.")
            kind = raw_json_operation["kind"]
            if kind in {"json_project", "json_join_aliases", "json_validate_partition", "json_validate_allowed_values"}:
                fieldmap = raw_json_operation.get("fields")
                if kind == "json_project":
                    if (not isinstance(fieldmap, dict) or not fieldmap
                            or any(not isinstance(k, str) or not k or not isinstance(v, str) for k, v in fieldmap.items())):
                        raise ValueError("json_project requires fields mapping.")
                if kind == "json_validate_allowed_values":
                    if (not {"allowed_path", "values_path"} <= set(raw_json_operation)
                            or any(not isinstance(raw_json_operation.get(name), str)
                                   for name in ("allowed_path", "values_path"))
                            or "allowed" not in raw.get("json_inputs", {})
                            or raw_json_operation.get("null_policy", "forbid")
                                   not in {"forbid", "allow", "when_allowed_empty"}
                            or raw_json_operation.get("on_invalid", "report")
                                   not in {"report", "raise"}):
                        raise ValueError(
                            "json_validate_allowed_values requires allowed JSON,"
                            " allowed_path, values_path and valid policies."
                        )
                    from cli_agent.workflows.flow_json_relations import _tokens
                    if ("*" not in _tokens(raw_json_operation["allowed_path"])
                            or "*" not in _tokens(raw_json_operation["values_path"])):
                        raise ValueError("json_validate_allowed_values selectors must use array wildcards.")
                if kind == "json_join_aliases":
                    required = {"items_path", "item_id_path", "item_key_path",
                                "mapping_path", "mapping_id_path", "mapping_alias_path"}
                    if (not required <= set(raw_json_operation)
                            or not all(isinstance(raw_json_operation[k], str) for k in required)
                            or "mapping" not in raw.get("json_inputs", {})):
                        raise ValueError("json_join_aliases requires mapping JSON and ID selectors.")
                    prefix = raw_json_operation.get("id_prefix", "")
                    if not isinstance(prefix, str) or "${" in _INPUT_EXPR.sub("", prefix):
                        raise ValueError("json_join_aliases.id_prefix supports only flow inputs.")
                    _validate_input_references([prefix], declared_inputs=inputs, field="id_prefix")
                if kind == "json_validate_partition":
                    if ("source_records_path" in raw_json_operation
                            and (not isinstance(raw_json_operation["source_records_path"], str)
                                 or (raw_json_operation["source_records_path"] != ""
                                     and not raw_json_operation["source_records_path"].startswith("/")))):
                        raise ValueError("json_validate_partition.source_records_path must be a JSON pointer.")
                    if ("result_id_path" not in raw_json_operation
                            and (raw_json_operation.get("result_id_pattern") is not None
                                 or raw_json_operation.get("result_path_field") is not None
                                 or raw_json_operation.get("result_path_template") is not None
                                 or bool(raw_json_operation.get("result_id_prefix")))):
                        raise ValueError("json_validate_partition.result_id_path is required for ID-dependent checks.")
                    required = {"source_input", "source_path", "reference_template",
                                "distinct_path", "min_distinct", "selected_path",
                                "references_path", "excluded_path", "source_members_path",
                                "result_members_path", "member_fields"}
                    if (not required <= set(raw_json_operation)
                            or raw_json_operation["source_input"] not in inputs
                            or type(raw_json_operation["min_distinct"]) is not int
                            or not 1 <= raw_json_operation["min_distinct"] <= 100
                            or not isinstance(raw_json_operation["member_fields"], list)
                            or not raw_json_operation["member_fields"]
                            or any(not isinstance(v, str) for v in raw_json_operation["member_fields"])
                            or (raw_json_operation.get("member_patterns") is not None and
                                (not isinstance(raw_json_operation["member_patterns"], dict) or
                                 any(not isinstance(k, str) or not isinstance(v, str) for k, v in raw_json_operation["member_patterns"].items())))
                            or (raw_json_operation.get("result_id_pattern") is not None and
                                not isinstance(raw_json_operation["result_id_pattern"], str))
                            or any(not isinstance(raw_json_operation[k], str) for k in required - {"min_distinct", "member_fields"})):
                        raise ValueError("json_validate_partition requires generic ID selectors and source_input.")
            if child_flow is not None or prompt_value is not None:
                raise ValueError(
                    "json_operation must not be combined with prompt_file or flow."
                )
        if child_flow is not None and prompt_value is not None:
            raise ValueError(
                f"steps[{index}] must not set flow and prompt_file simultaneously."
            )
        if child_flow is None and prompt_value is None and raw_json_operation is None and raw_filesystem_operation is None and raw_python_script is None and raw_skill_script is None and raw_skill_inventory is None:
            raise ValueError(
                f"steps[{index}] requires a model, subflow or deterministic operation."
            )
        prompt_file = (
            Path(_string(prompt_value, field=f"steps[{index}].prompt_file"))
            if prompt_value is not None
            else None
        )

        raw_flow_input = raw.get("input", {})
        if not isinstance(raw_flow_input, dict):
            raise ValueError(f"steps[{index}].input must be a table.")
        flow_input: dict[str, Any] = {}
        for name, value in raw_flow_input.items():
            if not isinstance(name, str) or _STEP_ID.fullmatch(name) is None:
                raise ValueError(
                    f"Invalid input name {name!r} in steps[{index}].input."
                )
            flow_input[name] = _expand_global_input_vars(
                value,
                variables=global_variables,
                field=f"steps[{index}].input.{name}",
            )

        if raw_json_operation is not None:
            forbidden = {
                "config", "model", "context_file", "add_file_context",
                "add_web_context", "workspace_access", "with_data", "with_mcp",
                "retry", "approve_tools", "tool_policy", "vars", "conversation_items",
                "conversation_final_prompt_file", "exclude_paths",
            }
            if forbidden & set(raw):
                raise ValueError(
                    "json_operation must not set model, tool or "
                    "Workspace-Optionen konfigurieren."
                )
            if raw.get("response_format", "json") != "json":
                raise ValueError("json_operation requires response_format=json.")
            if "output" not in raw or raw.get("foreach") is not None:
                raise ValueError("json_operation requires output without foreach.")
        if child_flow is not None:
            regular_only = {
                "config", "model", "prompt_file", "context_file",
                "add_file_context", "add_web_context", "output",
                "overwrite_output", "workspace_access", "with_data",
                "with_mcp", "exclude_paths", "retry", "response_format", "output_schema", "output_schema_enums",
                "approve_tools", "vars", "conversation_items", "tool_policy",
                "conversation_final_prompt_file", "json_inputs", "json_operation",
            }
            conflicting = sorted(regular_only & set(raw))
            if conflicting:
                raise ValueError(
                    f"Subflow step {step_id!r} must not set these keys: "
                    + ", ".join(conflicting)
                )
        elif raw_flow_input:
            raise ValueError(
                f"steps[{index}].input is allowed only together with flow."
            )

        context_value = raw.get("context_file")
        add_file_context_value = raw.get("add_file_context")
        if context_value is not None and add_file_context_value is not None:
            raise ValueError(
                f"steps[{index}] must not set context_file simultaneously with "
                "und add_file_context setzen."
            )
        effective_context_value = (
            add_file_context_value
            if add_file_context_value is not None
            else context_value
        )
        context_field = (
            f"steps[{index}].add_file_context"
            if add_file_context_value is not None
            else f"steps[{index}].context_file"
        )
        if effective_context_value is None:
            context_files: tuple[Path, ...] = ()
        else:
            raw_contexts = (
                effective_context_value
                if isinstance(effective_context_value, list)
                else [effective_context_value]
            )
            if not raw_contexts or not all(
                isinstance(value, str) and value.strip()
                for value in raw_contexts
            ):
                raise ValueError(
                    f"{context_field} must be a nonempty string or "
                    "a list of nonempty strings."
                )
            context_strings = tuple(value.strip() for value in raw_contexts)
            if len(context_strings) != len(set(context_strings)):
                raise ValueError(
                    f"{context_field} must not contain duplicate files."
                )
            if any(
                _ITEM_EXPR.search(value)
                or _CONVERSATION_ITEM_EXPR.search(value)
                or _PREVIOUS_OUTPUT_EXPR.search(value)
                for value in context_strings
            ):
                raise ValueError(
                    f"{context_field} must not be parameterized from foreach, conversation "
                    "or previous_output data."
                )
            context_files = tuple(Path(value) for value in context_strings)

        raw_web_context = raw.get("add_web_context", [])
        if (
            not isinstance(raw_web_context, list)
            or not all(
                isinstance(value, str) and value.strip()
                for value in raw_web_context
            )
        ):
            raise ValueError(
                f"steps[{index}].add_web_context must be a list "
                "of nonempty URLs."
            )
        add_web_context = tuple(
            value.strip()
            for value in raw_web_context
        )
        if len(add_web_context) != len(set(add_web_context)):
            raise ValueError(
                f"steps[{index}].add_web_context must not contain "
                "doppelten URLs enthalten."
            )
        if any(
            _ITEM_EXPR.search(value)
            or _CONVERSATION_ITEM_EXPR.search(value)
            or _PREVIOUS_OUTPUT_EXPR.search(value)
            for value in add_web_context
        ):
            raise ValueError(
                f"steps[{index}].add_web_context must not be parameterized from foreach, "
                "Conversation- or previous_output data."
            )

        config_value = raw.get("config")
        config = (
            Path(
                _string(
                    config_value,
                    field=f"steps[{index}].config",
                )
            )
            if config_value is not None
            else global_config
        )
        model_value = raw.get("model")
        model = (
            _string(
                model_value,
                field=f"steps[{index}].model",
            )
            if model_value is not None
            else global_model
        )

        output_value = raw.get("output")
        output = (
            _string(
                output_value,
                field=f"steps[{index}].output",
            )
            if output_value is not None
            else None
        )
        if output is not None and (
            _CONVERSATION_ITEM_EXPR.search(output)
            or _PREVIOUS_OUTPUT_EXPR.search(output)
        ):
            raise ValueError(
                f"steps[{index}].output must not be parameterized from conversation or "
                "previous_output data."
            )
        overwrite_output = raw.get("overwrite_output", False)
        if not isinstance(overwrite_output, bool):
            raise ValueError(
                f"steps[{index}].overwrite_output must be boolean."
            )

        workspace_access_value = raw.get("workspace_access", "none")
        if workspace_access_value not in {"none", "read", "write"}:
            raise ValueError(
                f"steps[{index}].workspace_access must be "
                "'none', 'read' or 'write'."
            )
        workspace_access = str(workspace_access_value)
        tool_policy = raw.get("tool_policy")
        if tool_policy is not None:
            if (not isinstance(tool_policy, dict) or "allowed_tools" not in tool_policy
                    or set(tool_policy) - {"allowed_tools", "write_paths", "mkdir_paths"}):
                raise ValueError(f"steps[{index}].tool_policy has invalid keys.")
            for key in ("allowed_tools", "write_paths", "mkdir_paths"):
                values = tool_policy.get(key, [])
                if (not isinstance(values, list) or len(values) > 100
                        or any(not isinstance(item, str) or not item.strip() for item in values)
                        or len(set(values)) != len(values)):
                    raise ValueError(f"steps[{index}].tool_policy.{key} must be unique nonempty strings.")
            if any("${" in value for value in tool_policy["allowed_tools"]):
                raise ValueError("tool_policy.allowed_tools may not be dynamic.")
            if workspace_access != "write" and (
                tool_policy.get("write_paths") or tool_policy.get("mkdir_paths")
            ):
                raise ValueError("tool_policy write paths require workspace_access=write.")
            if tool_policy.get("write_paths") and not {"os__write_file", "os__edit_file"} & set(tool_policy["allowed_tools"]):
                raise ValueError("tool_policy.write_paths require os__write_file or os__edit_file.")
            if tool_policy.get("mkdir_paths") and "os__make_directory" not in tool_policy["allowed_tools"]:
                raise ValueError("tool_policy.mkdir_paths require os__make_directory.")
            if workspace_access == "write" and (
                {"os__write_file", "os__edit_file", "os__make_directory"} & set(tool_policy["allowed_tools"])
            ) and "write_paths" not in tool_policy:
                raise ValueError("tool_policy scoped writes must explicitly declare write_paths.")

        with_data = raw.get("with_data", False)
        if not isinstance(with_data, bool):
            raise ValueError(
                f"steps[{index}].with_data must be boolean."
            )

        raw_with_mcp = raw.get("with_mcp", [])
        if (
            not isinstance(raw_with_mcp, list)
            or not all(
                isinstance(name, str) and name.strip()
                for name in raw_with_mcp
            )
        ):
            raise ValueError(
                f"steps[{index}].with_mcp must be a list "
                "of nonempty MCP server names."
            )
        with_mcp = tuple(name.strip() for name in raw_with_mcp)
        if any("${" in name for name in with_mcp):
            raise ValueError(
                f"steps[{index}].with_mcp must not contain dynamic "
                "Flow-Platzhalter enthalten."
            )

        step_excluded_paths = _path_list(
            raw.get("exclude_paths"),
            field=f"steps[{index}].exclude_paths",
        )
        if step_excluded_paths and workspace_access == "none":
            raise ValueError(
                f"steps[{index}].exclude_paths requires workspace_access='read' "
                "or 'write'."
            )

        response_format_value = raw.get(
            "response_format", "json" if any(v is not None for v in (raw_json_operation, raw_filesystem_operation, raw_python_script, raw_skill_script, raw_skill_inventory)) else "text"
        )
        if response_format_value not in {"text", "json"}:
            raise ValueError(
                f"steps[{index}].response_format must be 'text' or 'json'."
            )
        response_format = str(response_format_value)
        if any(v is not None for v in (raw_python_script, raw_skill_inventory)) and response_format != "json":
            raise ValueError("Python and skill inventory steps require response_format=json.")
        raw_validator = raw.get("output_validator")
        if raw_validator is not None:
            if (response_format != "json" or prompt_value is None or child_flow is not None
                    or any(op is not None for op in (
                        raw_python_script, raw_json_operation, raw_filesystem_operation,
                        raw_skill_script, raw_skill_inventory,
                    ))):
                raise ValueError("output_validator requires a JSON model step.")
            raw_validator = prepare_validator_config(workspace, raw_validator, flow_root=flow_root)
        output_schema = None
        schema_path = None
        schema_name = raw.get("output_schema")
        if schema_name is not None:
            if response_format != "json" or (prompt_value is None and raw_python_script is None and raw_skill_script is None and raw_skill_inventory is None) or raw_json_operation is not None or raw_filesystem_operation is not None or child_flow is not None:
                raise ValueError(f"steps[{index}].output_schema requires a JSON model step.")
            if not isinstance(schema_name, str) or not schema_name.strip() or "${" in schema_name:
                raise ValueError(f"steps[{index}].output_schema must be a static file path.")
            from cli_agent.models.json_contract import check_json_contract
            schema_path = _flow_resource_path(
                resource_root, schema_name,
                purpose=f"Schema for step {step_id!r}", must_exist=True,
            )
            try:
                with schema_path.open("rb") as schema_file:
                    schema_bytes = schema_file.read(65537)
                if len(schema_bytes) > 65536:
                    raise ValueError("JSON Schema exceeds the 64 KiB limit.")
                output_schema = check_json_contract(json.loads(schema_bytes))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Invalid JSON Schema file for step {step_id!r}: {exc}") from exc
        # Bind the enum keyword of selected schema objects to earlier
        # structured step outputs, declared flow inputs, or foreach items.
        raw_schema_enums = raw.get("output_schema_enums", {})
        if not isinstance(raw_schema_enums, dict):
            raise ValueError(f"steps[{index}].output_schema_enums must be a table.")
        if raw_schema_enums and output_schema is None:
            raise ValueError(
                f"steps[{index}].output_schema_enums requires output_schema."
            )
        schema_enums: dict[str, str] = {}
        for pointer, reference in raw_schema_enums.items():
            if not isinstance(pointer, str) or not pointer.startswith("/"):
                raise ValueError("output_schema_enums keys must be JSON Pointers starting with '/'.")
            if not isinstance(reference, str):
                raise ValueError("output_schema_enums values must be reference strings.")
            from cli_agent.models.json_contract import schema_pointer_target
            target = schema_pointer_target(output_schema, pointer)
            if not isinstance(target, dict):
                raise ValueError(f"output_schema_enums target {pointer!r} must be a schema object.")
            if "enum" in target:
                raise ValueError(f"output_schema_enums target {pointer!r} already declares enum.")
            full = _DYNAMIC_VALUE_EXPR.fullmatch("${" + reference + "}")
            if full is None or full.group("step_output_path") is None and full.group("step_output_id") is not None:
                raise ValueError(f"Invalid output_schema_enums reference: {reference!r}.")
            if (full.group("step_output_id") is None
                    and full.group("input_path") is None
                    and full.group("item_path") is None):
                raise ValueError(
                    "output_schema_enums supports steps.<id>.output.<field>, "
                    "input.<field> or item.<field> references."
                )
            source_id = full.group("step_output_id")
            if source_id is not None and (source_id == step_id or source_id not in known_ids):
                raise ValueError(
                    f"output_schema_enums references non-prior step {source_id!r}."
                )
            if full.group("item_path") is not None and raw.get("foreach") is None:
                raise ValueError("output_schema_enums item reference requires foreach.")
            if full.group("input_path") is not None:
                root_input = full.group("input_path").split(".", 1)[0]
                if root_input not in inputs:
                    raise ValueError(f"Unknown output_schema_enums input {root_input!r}.")
            if len(schema_enums) >= 32:
                raise ValueError("output_schema_enums is limited to 32 bindings.")
            schema_enums[pointer] = reference
        json_restart_attempts = raw.get("json_restart_attempts", 0)
        if (type(json_restart_attempts) is not int
                or not 0 <= json_restart_attempts <= 2):
            raise ValueError(
                f"steps[{index}].json_restart_attempts must be between 0 and 2."
            )
        if json_restart_attempts and (
            response_format != "json"
            or raw_json_operation is not None
            or raw_filesystem_operation is not None
            or child_flow is not None
            or prompt_value is None
            or raw.get("conversation_items") is not None
        ):
            raise ValueError(
                f"steps[{index}].json_restart_attempts requires a JSON model "
                "prompt step without conversation_items."
            )

        raw_retry = raw.get("retry")
        retry_policy = global_retry_policy
        if raw_retry is not None:
            if not isinstance(raw_retry, dict):
                raise ValueError(
                    f"steps[{index}].retry must be a table."
                )
            unknown_retry = set(raw_retry) - allowed_retry
            if unknown_retry:
                raise ValueError(
                    f"steps[{index}].retry contains unknown keys: "
                    + ", ".join(sorted(unknown_retry))
                )
            inherited_retry = global_retry_policy or ModelRetryPolicy()
            retry_policy = ModelRetryPolicy(
                max_attempts=raw_retry.get(
                    "max_attempts",
                    inherited_retry.max_attempts,
                ),
                initial_delay_seconds=raw_retry.get(
                    "initial_delay_seconds",
                    inherited_retry.initial_delay_seconds,
                ),
                backoff_multiplier=raw_retry.get(
                    "backoff_multiplier",
                    inherited_retry.backoff_multiplier,
                ),
                max_delay_seconds=raw_retry.get(
                    "max_delay_seconds",
                    inherited_retry.max_delay_seconds,
                ),
            )

        raw_approve_tools = raw.get("approve_tools", [])
        if (
            not isinstance(raw_approve_tools, list)
            or not all(
                isinstance(value, str) and value.strip()
                for value in raw_approve_tools
            )
        ):
            raise ValueError(
                f"steps[{index}].approve_tools must be a list "
                "of nonempty tool names."
            )
        approve_tools = tuple(value.strip() for value in raw_approve_tools)
        if len(approve_tools) != len(set(approve_tools)):
            raise ValueError(
                f"steps[{index}].approve_tools must not contain "
                "doppelten Toolnamen enthalten."
            )
        if any(
            _ITEM_EXPR.search(value)
            or _CONVERSATION_ITEM_EXPR.search(value)
            or _PREVIOUS_OUTPUT_EXPR.search(value)
            for value in approve_tools
        ):
            raise ValueError(
                f"steps[{index}].approve_tools must not be parameterized from foreach, "
                "Conversation- or previous_output data."
            )

        raw_vars = raw.get("vars", {})
        if not isinstance(raw_vars, dict):
            raise ValueError(
                f"steps[{index}].vars must be a table."
            )
        variables: dict[str, str] = {}
        for name, value in raw_vars.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise ValueError(
                    f"steps[{index}].vars may contain only "
                    "string-to-string values."
                )
            variables[name] = value

        raw_json_inputs = raw.get("json_inputs", {})
        if not isinstance(raw_json_inputs, dict):
            raise ValueError(f"steps[{index}].json_inputs must be a table.")
        json_inputs: dict[str, JsonInputSpec] = {}
        for name, definition in raw_json_inputs.items():
            if not isinstance(name, str) or _STEP_ID.fullmatch(name) is None:
                raise ValueError(f"Invalid json_inputs name: {name!r}.")
            if name in variables or name in global_variables:
                raise ValueError(
                    f"json_inputs variable {name!r} conflicts with vars."
                )
            if not isinstance(definition, dict) or (
                set(definition) - {"path", "iterate"}
            ):
                raise ValueError(
                    f"steps[{index}].json_inputs.{name} requires path and "
                    "optional iterate."
                )
            path_template = _string(
                definition.get("path"),
                field=f"steps[{index}].json_inputs.{name}.path",
            )
            iterate_value = definition.get("iterate")
            iterate = (
                _string(
                    iterate_value,
                    field=f"steps[{index}].json_inputs.{name}.iterate",
                )
                if iterate_value is not None
                else None
            )
            if iterate is not None and _JSON_INPUT_ITERATE.fullmatch(iterate) is None:
                raise ValueError(
                    f"steps[{index}].json_inputs.{name}.iterate must be a "
                    "select an input/item list using []."
                )
            if "${" in _JSON_INPUT_TEMPLATE.sub("", path_template):
                raise ValueError(
                    f"steps[{index}].json_inputs.{name}.path contains "
                    "unsupported placeholders."
                )
            if "${each" in path_template and iterate is None:
                raise ValueError(
                    f"steps[{index}].json_inputs.{name}.path uses "
                    "each without iterate."
                )
            if "${item" in path_template and raw.get("foreach") is None:
                raise ValueError(
                    f"steps[{index}].json_inputs.{name}.path uses "
                    "item without foreach."
                )
            if "${iteration.id}" in path_template and raw.get("foreach") is None:
                raise ValueError(
                    f"steps[{index}].json_inputs.{name}.path uses "
                    "iteration.id without foreach."
                )
            if iterate is not None and iterate.startswith("item.") and raw.get("foreach") is None:
                raise ValueError(
                    f"steps[{index}].json_inputs.{name}.iterate uses "
                    "item without foreach."
                )
            _validate_input_references(
                [path_template],
                declared_inputs=inputs,
                field=f"steps[{index}].json_inputs.{name}.path",
            )
            if iterate is not None and iterate.startswith("input."):
                root_name = iterate[6:].split(".", 1)[0].split("[", 1)[0]
                if root_name not in inputs:
                    raise ValueError(
                        f"steps[{index}].json_inputs.{name}.iterate "
                        f"references unknown input {root_name!r}."
                    )
            json_inputs[name] = JsonInputSpec(
                path=path_template, iterate=iterate,
            )
        if raw_skill_script is not None:
            for entry in raw_skill_script.get("inputs", []):
                if "json_input" in entry and entry["json_input"] not in json_inputs:
                    raise ValueError("skill_script json_input must name a declared json_inputs entry.")
        if (
            raw_json_operation is not None
            and raw_json_operation["input"] not in json_inputs
        ):
            raise ValueError(
                f"steps[{index}].json_operation.input must be a json_inputs name."
            )

        input_reference_values = list(variables.values())
        if output is not None:
            input_reference_values.append(output)
        _validate_input_references(
            input_reference_values,
            declared_inputs=inputs,
            field=f"steps[{index}]",
        )
        flow_input_strings = _iter_string_values(flow_input)
        _validate_input_references(
            flow_input_strings,
            declared_inputs=inputs,
            field=f"steps[{index}].input",
        )
        if any(
            _PREVIOUS_OUTPUT_EXPR.search(value)
            or _CONVERSATION_ITEM_EXPR.search(value)
            for value in flow_input_strings
        ):
            raise ValueError(
                f"steps[{index}].input must not use previous_output and "
                "conversation.item."
            )

        for value in [*variables.values(), *flow_input_strings]:
            for match in _DYNAMIC_VALUE_EXPR.finditer(value):
                source_id = match.group("step_output_id")
                if source_id is None:
                    continue
                if source_id not in known_ids or source_id == step_id:
                    raise ValueError(
                        f"steps[{index}] may only reference output from a previous "
                        f"step: {source_id!r}."
                    )

        foreach_value = raw.get("foreach")
        foreach = (
            _string(
                foreach_value,
                field=f"steps[{index}].foreach",
            )
            if foreach_value is not None
            else None
        )
        conversation_items_value = raw.get("conversation_items")
        conversation_items: tuple[Any, ...] | str | None
        if conversation_items_value is None:
            conversation_items = None
        elif isinstance(conversation_items_value, list):
            if len(conversation_items_value) > MAX_FOREACH_ITEMS:
                raise ValueError(
                    f"steps[{index}].conversation_items contains more than "
                    f"{MAX_FOREACH_ITEMS} items."
                )
            conversation_items = tuple(conversation_items_value)
        elif isinstance(conversation_items_value, str) and conversation_items_value.strip():
            conversation_items = conversation_items_value.strip()
        else:
            raise ValueError(
                f"steps[{index}].conversation_items must be a list or "
                "a nonempty string."
            )

        final_prompt_value = raw.get("conversation_final_prompt_file")
        conversation_final_prompt_file = (
            Path(
                _string(
                    final_prompt_value,
                    field=f"steps[{index}].conversation_final_prompt_file",
                )
            )
            if final_prompt_value is not None
            else None
        )
        if conversation_final_prompt_file is not None and conversation_items is None:
            raise ValueError(
                f"steps[{index}].conversation_final_prompt_file requires "
                "conversation_items."
            )
        if isinstance(conversation_items, str):
            item_match = _ITEM_EXPR.fullmatch(conversation_items)
            source_match = _FOREACH.fullmatch(conversation_items)
            if item_match is not None:
                if foreach is None:
                    raise ValueError(
                        f"steps[{index}].conversation_items uses "
                        "${item...} without foreach."
                    )
            elif source_match is not None:
                source_id = source_match.group(1)
                if source_id == step_id or source_id not in known_ids:
                    raise ValueError(
                        f"steps[{index}].conversation_items may only reference a "
                        f"previous step: {source_id!r}."
                    )
            else:
                raise ValueError(
                    f"steps[{index}].conversation_items must be either a "
                    "static list, ${item...} or "
                    "steps.<id>.output[.<path>]."
                )
        if (
            isinstance(conversation_items, tuple)
            and not conversation_items
            and conversation_final_prompt_file is None
        ):
            raise ValueError(
                f"steps[{index}].conversation_items cannot be empty without "
                "conversation_final_prompt_file."
            )

        iteration_id_value = raw.get("iteration_id")
        iteration_id = (
            _string(
                iteration_id_value,
                field=f"steps[{index}].iteration_id",
            )
            if iteration_id_value is not None
            else None
        )
        if iteration_id is not None and foreach is None:
            raise ValueError(
                f"steps[{index}].iteration_id is only allowed with foreach."
            )
        if iteration_id is not None and _ITERATION_ID_EXPR.search(iteration_id):
            raise ValueError(
                f"steps[{index}].iteration_id must not "
                "'${iteration.id}' verwenden."
            )
        if iteration_id is not None:
            _validate_input_references(
                [iteration_id],
                declared_inputs=inputs,
                field=f"steps[{index}].iteration_id",
            )
        if foreach is not None:
            input_match = _INPUT_FOREACH.fullmatch(foreach)
            if input_match is not None:
                _validate_input_references(
                    ["${" + foreach + "}"],
                    declared_inputs=inputs,
                    field=f"steps[{index}].foreach",
                )
            else:
                match = _FOREACH.fullmatch(foreach)
                if match is None:
                    raise ValueError(
                        f"steps[{index}].foreach must reference "
                        "steps.<id>.output[.<path>] or input.<path>."
                    )
                source_id = match.group(1)
                if source_id not in known_ids:
                    raise ValueError(
                        f"steps[{index}].foreach may only reference a "
                        f"previous step: {source_id!r}."
                    )
        else:
            dynamic_values = [*variables.values(), *flow_input_strings]
            if output is not None:
                dynamic_values.append(output)
            if any(
                _ITEM_EXPR.search(value) or _ITERATION_ID_EXPR.search(value)
                for value in dynamic_values
            ):
                raise ValueError(
                    f"steps[{index}] uses "
                    "${item...} without foreach."
                )

        if conversation_items is None and any(
            _CONVERSATION_ITEM_EXPR.search(value)
            for value in variables.values()
        ):
            raise ValueError(
                f"steps[{index}] uses ${{conversation.item...}} "
                "without conversation_items."
            )

        uses_previous_output = any(
            _PREVIOUS_OUTPUT_EXPR.search(value)
            for value in variables.values()
        )
        if uses_previous_output and (
            output is None
            or not overwrite_output
            or response_format != "json"
        ):
            raise ValueError(
                f"steps[{index}] may use ${{previous_output...}} only with "
                "response_format='json', output und overwrite_output=true verwenden."
            )

        ai_label = validate_mode(raw["ai_label"]) if "ai_label" in raw else None
        ai_label_position = validate_position(raw["ai_label_position"]) if "ai_label_position" in raw else None
        if (ai_label is not None or ai_label_position is not None) and (prompt_file is None or output is None):
            raise ValueError(f"steps[{index}].ai_label/ai_label_position requires a model/conversation step with output.")
        steps.append(
            FlowStep(
                step_id=step_id,
                config=config,
                model=model,
                prompt_file=prompt_file,
                flow=child_flow,
                flow_input=flow_input,
                context_files=context_files,
                add_web_context=add_web_context,
                output=output,
                overwrite_output=overwrite_output,
                workspace_access=workspace_access,
                with_data=with_data,
                with_mcp=with_mcp,
                retry_policy=retry_policy,
                retry_overrides=dict(raw_retry) if raw_retry is not None else None,
                response_format=response_format,
                output_schema=output_schema,
                output_schema_path=schema_path,
                output_schema_enums=schema_enums or None,
                json_restart_attempts=json_restart_attempts,
                approve_tools=approve_tools,
                tool_policy=dict(tool_policy) if tool_policy is not None else None,
                variables=variables,
                global_variables=global_variables,
                foreach=foreach,
                max_foreach_items=max_foreach_items,
                json_inputs=json_inputs,
                json_operation=dict(raw_json_operation) if raw_json_operation else None,
                filesystem_operation=dict(raw_filesystem_operation) if raw_filesystem_operation else None,
                python_script=dict(raw_python_script) if raw_python_script else None,
                conversation_items=conversation_items,
                conversation_final_prompt_file=conversation_final_prompt_file,
                iteration_id=iteration_id,
                excluded_paths=step_excluded_paths,
                when=when,
                system_prompt=step_system_prompt,
                skills=skills,
                skill_script=raw_skill_script,
                skill_context_inventory=raw_skill_inventory,
                output_validator=raw_validator,
                skill_resources=skill_resources,
                flow_root=flow_root,
                ai_label=ai_label,
                ai_label_position=ai_label_position,
            )
        )

    for label, selector in (
        ("result", result_selector),
        ("result_fallback", fallback_selector),
    ):
        if selector is None:
            continue
        match = _FOREACH.fullmatch(selector)
        if match is None or match.group(1) not in known_ids:
            raise ValueError(
                f"{label} must refer to the output of a known step."
            )

    if not set(checkpoint_preserve_steps).issubset(known_ids):
        raise ValueError("checkpoint.preserve_steps refers to unknown steps.")

    return FlowDefinition(
        source=source,
        steps=tuple(steps),
        excluded_paths=excluded_paths,
        inputs=inputs,
        result=result_selector,
        result_fallback=fallback_selector,
        retry_policy=global_retry_policy,
        checkpoint_snapshot_max_bytes=max_snapshot_bytes,
        checkpoint_max_candidates=max_candidates,
        retain_intermediate=retain_intermediate,
        checkpoint_preserve_steps=checkpoint_preserve_steps,
        max_foreach_items=max_foreach_items,
        system_prompt=flow_system_prompt,
        flow_root=flow_root,
        workspace_root=workspace,
        input_defaults=input_defaults,
    )


from cli_agent.workflows.flow_json_operations import _JsonNumber, _json_dump_string, _json_dumps_preserving_numbers


def _lookup(
    value: Any,
    path: str | None,
    *,
    label: str,
) -> Any:
    current = value
    if path:
        for part in path.split("."):
            if not isinstance(current, dict) or part not in current:
                raise ValueError(
                    f"{label} has no field {part!r}."
                )
            current = current[part]
    return current


def _render_item_text(
    template: str,
    item: Any,
) -> str:
    def replace(match: re.Match[str]) -> str:
        path = match.group(1)
        value = (
            _lookup(
                item,
                path,
                label="foreach-Element",
            )
            if path
            else item
        )
        if isinstance(value, (dict, list)):
            return _json_dumps_preserving_numbers(value)
        if value is None:
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    return _ITEM_EXPR.sub(replace, template)


def _render_iteration_text(
    template: str,
    *,
    item: Any,
    iteration_id: str | None,
) -> str:
    rendered = template
    if iteration_id is not None:
        rendered = _ITERATION_ID_EXPR.sub(iteration_id, rendered)
    return _render_item_text(rendered, item)


def _render_input_text(
    template: str,
    flow_input: dict[str, Any],
) -> str:
    def replace(match: re.Match[str]) -> str:
        value = _lookup(
            flow_input,
            match.group(1),
            label="Flow-Input",
        )
        if isinstance(value, (dict, list)):
            return _json_dumps_preserving_numbers(value)
        if value is None:
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    return _INPUT_EXPR.sub(replace, template)


def _dynamic_value(
    match: re.Match[str],
    *,
    item: Any,
    iteration_id: str | None,
    conversation_item: Any,
    previous_output: Any,
    outputs: dict[str, str],
    flow_input: dict[str, Any],
) -> Any:
    if match.group("iteration") is not None:
        if iteration_id is None:
            raise ValueError("${iteration.id} is unavailable without foreach.")
        return iteration_id
    if match.group("item_path") is not None or match.group(0).startswith("${item"):
        return _lookup(
            item,
            match.group("item_path"),
            label="foreach-Element",
        )
    if match.group(0).startswith("${previous_output"):
        return _lookup(
            previous_output,
            match.group("previous_output_path"),
            label="previous_output",
        )
    if match.group("input_path") is not None or match.group(0).startswith("${input"):
        return _lookup(
            flow_input,
            match.group("input_path"),
            label="Flow-Input",
        )
    if match.group("step_output_id") is not None:
        source_id = match.group("step_output_id")
        if source_id not in outputs:
            raise ValueError(
                f"Output of step {source_id!r} is not available yet."
            )
        path = match.group("step_output_path")
        if path is None:
            return outputs[source_id]
        parsed = _parse_structured_output(
            outputs[source_id],
            step_id=source_id,
        )
        return _lookup(
            parsed,
            path,
            label=f"Output of step {source_id!r}",
        )
    return _lookup(
        conversation_item,
        match.group("conversation_path"),
        label="Conversation-Element",
    )


def _render_dynamic_text(
    template: str,
    *,
    item: Any,
    iteration_id: str | None,
    conversation_item: Any,
    previous_output: Any,
    outputs: dict[str, str],
    flow_input: dict[str, Any],
) -> str:
    def replace(match: re.Match[str]) -> str:
        value = _dynamic_value(
            match,
            item=item,
            iteration_id=iteration_id,
            conversation_item=conversation_item,
            previous_output=previous_output,
            outputs=outputs,
            flow_input=flow_input,
        )
        is_previous_output = match.group(0).startswith("${previous_output")
        if (
            is_previous_output
            and match.group("previous_output_path") is None
        ):
            return _json_dumps_preserving_numbers(value)
        if isinstance(value, (dict, list)):
            return _json_dumps_preserving_numbers(value)
        if value is None:
            return "null" if is_previous_output else ""
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    return _DYNAMIC_VALUE_EXPR.sub(replace, template)


def _render_flow_input_value(
    value: Any,
    *,
    item: Any,
    iteration_id: str | None,
    outputs: dict[str, str],
    output_json: dict[str, bool],
    flow_input: dict[str, Any],
) -> Any:
    if isinstance(value, str):
        full = _DYNAMIC_VALUE_EXPR.fullmatch(value)
        if full is not None:
            rendered_value = _dynamic_value(
                full,
                item=item,
                iteration_id=iteration_id,
                conversation_item=None,
                previous_output=None,
                outputs=outputs,
                flow_input=flow_input,
            )
            source_id = full.group("step_output_id")
            if (
                source_id is not None
                and full.group("step_output_path") is None
                and output_json.get(source_id, False)
            ):
                return _parse_structured_output(
                    outputs[source_id],
                    step_id=source_id,
                )
            return rendered_value
        return _render_dynamic_text(
            value,
            item=item,
            iteration_id=iteration_id,
            conversation_item=None,
            previous_output=None,
            outputs=outputs,
            flow_input=flow_input,
        )
    if isinstance(value, list):
        return [
            _render_flow_input_value(
                item_value,
                item=item,
                iteration_id=iteration_id,
                outputs=outputs,
                output_json=output_json,
                flow_input=flow_input,
            )
            for item_value in value
        ]
    if isinstance(value, dict):
        return {
            key: _render_flow_input_value(
                item_value,
                item=item,
                iteration_id=iteration_id,
                outputs=outputs,
                output_json=output_json,
                flow_input=flow_input,
            )
            for key, item_value in value.items()
        }
    return value


def _resolve_step_schema_enums(
    step: FlowStep,
    *,
    outputs: dict[str, str],
    flow_input: dict[str, Any],
    item: Any = None,
    allow_unavailable: bool = False,
) -> FlowStep | None:
    """Materialize enum values without mutating the cached FlowDefinition.

    Only existing, typed flow values are accepted. In the run-start planner,
    an unavailable earlier step prevents publication of an unvalidated
    checkpoint; the fingerprint can still be captured for runtime verification.
    """
    if not step.output_schema_enums:
        return step
    if not (step.output_schema is not None):
        raise AssertionError("Runtime invariant failed: step.output_schema is not None")
    from cli_agent.models.json_contract import (
        check_json_contract, schema_pointer_target,
    )

    concrete = copy.deepcopy(step.output_schema)
    for pointer, reference in step.output_schema_enums.items():
        match = _DYNAMIC_VALUE_EXPR.fullmatch("${" + reference + "}")
        if not (match is not None):  # Checked while loading the flow
            raise AssertionError("Runtime invariant failed: match is not None")
        prior_id = match.group("step_output_id")
        if prior_id is not None and prior_id not in outputs:
            if allow_unavailable:
                return None
            raise ValueError(
                f"Enum source step {prior_id!r} is not available for "
                f"step {step.step_id!r}."
            )
        value = _dynamic_value(
            match,
            item=item,
            iteration_id=None,
            conversation_item=None,
            previous_output=None,
            outputs=outputs,
            flow_input=flow_input,
        )
        if not isinstance(value, list) or not 1 <= len(value) <= MAX_FOREACH_ITEMS:
            raise ValueError(
                f"output_schema_enums {pointer!r} requires a nonempty JSON array "
                f"of at most {MAX_FOREACH_ITEMS} allowed values."
            )
        # _parse_structured_output preserves numeric JSON literals as
        # _JsonNumber instances; decode them back to ordinary JSON numbers.
        encoded = _json_dumps_preserving_numbers(value)
        if len(encoded.encode("utf-8")) > 65536:
            raise ValueError("output_schema_enums exceeds 64 KiB.")
        value = json.loads(encoded)
        if any(
            entry is not None and type(entry) not in (str, bool, int, float)
            for entry in value
        ):
            raise ValueError(
                f"output_schema_enums {pointer!r} accepts only scalar JSON values."
            )
        target = schema_pointer_target(concrete, pointer)
        if not (isinstance(target, dict)):
            raise AssertionError("Runtime invariant failed: isinstance(target, dict)")
        target["enum"] = value
    if len(json.dumps(concrete, ensure_ascii=False).encode("utf-8")) > 65536:
        raise ValueError(
            f"Effective output_schema for step {step.step_id!r} exceeds 64 KiB."
        )
    check_json_contract(concrete)
    return replace(step, output_schema=concrete, output_schema_enums=None)


def _conversation_items_for_iteration(
    step: FlowStep,
    *,
    outputs: dict[str, str],
    item: Any,
) -> list[Any] | None:
    source = step.conversation_items
    if source is None:
        return None
    if isinstance(source, tuple):
        values = list(source)
    else:
        item_match = _ITEM_EXPR.fullmatch(source)
        if item_match is not None:
            values = _lookup(
                item,
                item_match.group(1),
                label="foreach-Element",
            )
        else:
            match = _FOREACH.fullmatch(source)
            if not (match is not None):
                raise AssertionError("Runtime invariant failed: match is not None")
            source_id, path = match.groups()
            if source_id not in outputs:
                raise ValueError(
                    f"conversation_items-Source {source_id!r} besitzt keinen "
                    "available output."
                )
            parsed = _parse_structured_output(
                outputs[source_id],
                step_id=source_id,
            )
            values = _lookup(
                parsed,
                path,
                label=f"Output of step {source_id!r}",
            )
    if not isinstance(values, list):
        raise ValueError(
            f"conversation_items for step {step.step_id!r} is not a list."
        )
    if len(values) > MAX_FOREACH_ITEMS:
        raise ValueError(
            f"conversation_items contains {len(values)} items; "
            f"at most {MAX_FOREACH_ITEMS}."
        )
    if not values and step.conversation_final_prompt_file is None:
        raise ValueError(
            f"conversation_items for step {step.step_id!r} is empty and "
            "there is no conversation_final_prompt_file."
        )
    return values


def _iteration_ids(
    step: FlowStep,
    *,
    items: list[Any],
    flow_input: dict[str, Any] | None = None,
) -> list[str | None]:
    if step.foreach is None:
        return [None]
    if step.iteration_id is None:
        return [str(index) for index in range(1, len(items) + 1)]

    bases: list[str] = []
    rendered_template = _render_input_text(
        step.iteration_id,
        flow_input or {},
    )
    for item in items:
        base = _render_item_text(rendered_template, item).strip()
        if not base or _ITERATION_ID.fullmatch(base) is None:
            raise ValueError(
                f"Step {step.step_id!r} produces an invalid iteration_id "
                f"{base!r}; allowed characters are ASCII letters, Ziffern, '_' und '-'."
            )
        bases.append(base)

    reserved_bases = {base.casefold() for base in bases}
    used: set[str] = set()
    result: list[str] = []
    for base in bases:
        candidate = base
        if candidate.casefold() in used:
            suffix = 2
            candidate = f"{base}-{suffix}"
            while (
                candidate.casefold() in used
                or candidate.casefold() in reserved_bases
            ):
                suffix += 1
                candidate = f"{base}-{suffix}"
        used.add(candidate.casefold())
        result.append(candidate)
    return result


def _parse_structured_output(
    text: str,
    *,
    step_id: str,
) -> Any:
    raw = text.encode("utf-8")
    if len(raw) > MAX_STRUCTURED_OUTPUT_BYTES:
        raise ValueError(
            f"Output of step {step_id!r} exceeds the "
            f"JSON limit of {MAX_STRUCTURED_OUTPUT_BYTES} Bytes."
        )
    def reject_constant(value: str) -> None:
        raise ValueError(
            f"nonstandard JSON numeric constant {value!r}"
        )

    try:
        return json.loads(
            text,
            parse_float=_JsonNumber,
            parse_constant=reject_constant,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(
            f"Output of step {step_id!r} must be valid JSON: {exc}"
        ) from exc


def _output_owner(
    step: FlowStep,
    *,
    iteration_id: str | None,
) -> str:
    if step.foreach is None:
        return f"Step {step.step_id!r}"
    return f"Step {step.step_id!r}, Iteration {iteration_id!r}"


def _claim_output(
    claimed_outputs: dict[str, str],
    *,
    path: Path,
    owner: str,
    allow_replace: bool = False,
) -> None:
    key = _filesystem_path_key(path)
    previous_owner = claimed_outputs.get(key)
    if previous_owner is not None and not allow_replace:
        raise ValueError(
            f"Output file {path} is already claimed during this flow run by "
            f"{previous_owner}; {owner} must not reuse the same output "
            "."
        )
    claimed_outputs[key] = owner


def _check_ai_companion(step: FlowStep, *, workspace: Path, output: Path,
                        reserved_inputs: dict[str, Path], mode: str | None = None,
                        defer_existing_output: bool = False) -> None:
    """Validate metadata collisions before executing a labeled model step."""
    selected = step.ai_label if mode is None else mode
    if step.prompt_file is None:
        return
    companion = sidecar_path(output)
    if _filesystem_path_key(companion) in reserved_inputs and (
            selected in {"inline", "sidecar"} or matching_ai_sidecar(workspace, output) is not None):
        raise ValueError(f"AI output metadata for step {step.step_id!r} conflicts with a reserved flow input.")
    if selected not in {"inline", "sidecar"}:
        return
    # Compact validation may see a valid retained text artifact. At this
    # stage check only path safety; the marker/active execution owns reuse.
    if defer_existing_output:
        prepare_output_target(workspace, companion, overwrite=True, allow_missing_parent=True)
        return
    # Never re-label a reused checkpoint. For fresh labeled outputs,
    # preflight the companion with the same overwrite checks.
    if step.response_format != "json" or step.overwrite_output or not output.exists():
        prepare_ai_sidecar(workspace, output, overwrite=step.overwrite_output, allow_missing_parent=True)


def _effective_step_label(step: FlowStep, *, flow: FlowDefinition, workspace: Path,
                          config_loader: Callable[[Path | None], AppConfig],
                          admin_config_loader: Callable[[], AdminConfig]) -> str:
    if step.prompt_file is None or step.output is None:
        return "none"
    from cli_agent.settings.project_config import read_project_overrides
    path = _resolve_config(step, flow_dir=flow.source.parent) if step.config is not None else None
    config = load_config(path, workspace=workspace) if read_project_overrides(workspace) else config_loader(path)
    return effective_mode(getattr(config, "output_ai_label", "none"),
                          getattr(admin_config_loader(), "minimum_output_ai_label", "none"), step.ai_label)


def _claim_compact_preserved_outputs(
    record: compact_checkpoints.CompletionRecord,
    *,
    claimed_outputs: dict[str, str],
    namespace: str,
    reserved_inputs: dict[str, Path] | None = None,
) -> None:
    """Reclaim verified completed artifacts, including descendant outputs.

    A compact invocation is still a writer of its published files. Omitting
    these claims would allow later subflows to reuse its outputs as unrelated
    checkpoints. The caller uses a temporary claim map in preflight and the
    real claim map during execution.
    """
    for path, _is_json, allow_replace in record.preserved_outputs:
        if reserved_inputs is not None and _filesystem_path_key(path) in reserved_inputs:
            raise ValueError(
                f"Preserved compact output {path} conflicts with reserved "
                f"flow input: {reserved_inputs[_filesystem_path_key(path)]}"
            )
        _claim_output(
            claimed_outputs,
            path=path,
            owner=f"{namespace}compact-completed-output",
            allow_replace=allow_replace,
        )


def _checkpoint_fingerprint(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()


def _checkpoint_snapshot_key(
    step: FlowStep,
    output: Path,
) -> tuple[str, str]:
    return step.step_id, _filesystem_path_key(output)


class _CheckpointSchemaMismatch(ValueError):
    """A readable JSON checkpoint failed its declared output contract."""

    def __init__(self, message: str, text: str) -> None:
        super().__init__(message)
        self.text = text


def _verified_preflight_checkpoint(
    step: FlowStep,
    *,
    workspace: Path,
    output: Path | None,
    expected_fingerprint: bytes,
    delete_invalid_checkpoints: bool = False,
    preflight_only: bool = False,
) -> str | None:
    mismatch: _CheckpointSchemaMismatch | None = None
    try:
        checkpoint = _existing_json_checkpoint(
            step,
            workspace=workspace,
            output=output,
        )
    except _CheckpointSchemaMismatch as exc:
        if not delete_invalid_checkpoints:
            raise
        mismatch = exc
        checkpoint = exc.text
    if checkpoint is None:
        raise ValueError(
            f"JSON checkpoint of step {step.step_id!r} was changed after "
            f"Preflight entfernt: {output}"
        )
    if _checkpoint_fingerprint(checkpoint) != expected_fingerprint:
        raise ValueError(
            f"JSON checkpoint of step {step.step_id!r} was changed after "
            f"Preflight changed: {output}"
        )
    if mismatch is not None:
        # Batch preflight remains non-destructive. The actual iteration
        # re-verifies the same startup fingerprint immediately before removal.
        if preflight_only:
            return None
        if not (output is not None):
            raise AssertionError("Runtime invariant failed: output is not None")
        _delete_invalid_checkpoint(
            step, workspace=workspace, output=output,
            expected_fingerprint=expected_fingerprint, reason="schema",
        )
        return None
    return checkpoint


def _delete_invalid_checkpoint(
    step: FlowStep, *, workspace: Path, output: Path,
    expected_fingerprint: bytes, reason: str,
) -> None:
    # Preserve the existing safety checks for all checkpoint deletions.
    target = prepare_output_target(workspace, output, overwrite=True)
    if target.path != output:
        raise ValueError(f"Checkpoint path changed before deletion: {output}")
    _ensure_output_parent_directory(workspace, output)
    if _checkpoint_fingerprint(read_existing_output_text(
        workspace, output, max_bytes=MAX_STRUCTURED_OUTPUT_BYTES,
    )) != expected_fingerprint:
        raise ValueError(f"JSON checkpoint changed before deletion: {output}")
    # A model checkpoint may carry a verified companion. Do not silently
    # delete unknown or stale metadata. Explicit regeneration must not leave
    # a matching old label that blocks the next output write.
    companion = matching_ai_sidecar(workspace, output) if step.prompt_file is not None else None
    if companion is not None:
        companion.unlink()
    output.unlink()
    print(sanitize_terminal_text(
        f"Flow step {step.step_id}: deleted {reason}-invalid JSON checkpoint: {output}",
        multiline=False,
        escape_invisible_formatting=True,
        escape_literal_backslashes=True,
    ))


def _existing_json_output(
    step: FlowStep,
    *,
    workspace: Path,
    output: Path | None,
    validate_output_schema: bool = True,
) -> str | None:
    if (
        output is None
        or step.response_format != "json"
        or not output.exists()
    ):
        return None

    text = read_existing_output_text(
        workspace,
        output,
        max_bytes=MAX_STRUCTURED_OUTPUT_BYTES,
    )
    _parse_structured_output(text, step_id=step.step_id)
    if validate_output_schema and step.output_schema is not None:
        from cli_agent.models.json_contract import json_contract_error
        error = json_contract_error(text, step.output_schema)
        if error is not None:
            raise _CheckpointSchemaMismatch(
                f"JSON checkpoint for step {step.step_id!r} does not match "
                f"output_schema ({output}): {error}",
                text,
            )
    return text


def _existing_json_checkpoint(
    step: FlowStep,
    *,
    workspace: Path,
    output: Path | None,
) -> str | None:
    if step.overwrite_output:
        return None
    return _existing_json_output(
        step,
        workspace=workspace,
        output=output,
    )


def _previous_output_from_snapshot(
    step: FlowStep,
    *,
    workspace: Path,
    output: Path | None,
    fingerprints: dict[tuple[str, str], bytes | None],
) -> Any:
    if not _uses_previous_output(step):
        return None
    if not (output is not None):
        raise AssertionError("Runtime invariant failed: output is not None")
    key = _checkpoint_snapshot_key(step, output)
    if key not in fingerprints:
        raise ValueError(
            f"previous_output of step {step.step_id!r} could not be determined at "
            "run startup."
        )
    expected_fingerprint = fingerprints[key]
    if expected_fingerprint is None:
        return None

    text = _existing_json_output(
        step,
        workspace=workspace,
        output=output,
        validate_output_schema=False,
    )
    if text is None:
        raise ValueError(
            f"previous_output of step {step.step_id!r} was changed after "
            f"Run-Start entfernt: {output}"
        )
    if _checkpoint_fingerprint(text) != expected_fingerprint:
        raise ValueError(
            f"previous_output of step {step.step_id!r} was changed after "
            f"Run startup changed: {output}"
        )
    return _parse_structured_output(
        text,
        step_id=step.step_id,
    )


def _prepare_flow_output(
    step: FlowStep,
    *,
    workspace: Path,
    output: Path,
    defer_existing_output: bool = False,
    delete_invalid_checkpoints: bool = False,
) -> str | None:
    # A compact invocation may have a preserved artifact whose format is
    # different from an earlier static writer of the same path (e.g. JSON
    # overwritten by text). During structural validation, check only path
    # safety, not checkpoint content or overwrite permissions. The verified
    # compact completion record is checked before concrete execution; without
    # one, run-start snapshot/preflight and execution still enforce JSON
    # validity and overwrite_output=False before executing a model step.
    if defer_existing_output:
        prepare_output_target(
            workspace, output, overwrite=True, allow_missing_parent=True,
        )
        return None

    try:
        checkpoint = _existing_json_checkpoint(
            replace(step, output_schema=None) if step.output_schema_enums else step,
            workspace=workspace,
            output=output,
        )
    except _CheckpointSchemaMismatch as exc:
        if not delete_invalid_checkpoints:
            raise
        # Structural validation must never mutate the workspace.
        return exc.text
    if checkpoint is not None:
        return checkpoint

    prepare_output_target(
        workspace,
        output,
        overwrite=step.overwrite_output,
        allow_missing_parent=True,
    )
    return None


def _uses_previous_output(step: FlowStep) -> bool:
    return any(
        _PREVIOUS_OUTPUT_EXPR.search(value)
        for value in step.variables.values()
    )


def _subflow_inputs_resolvable_at_run_start(
    step: FlowStep,
    *,
    available_outputs: dict[str, str],
) -> bool:
    for value in _iter_string_values(step.flow_input):
        for match in _DYNAMIC_VALUE_EXPR.finditer(value):
            source_id = match.group("step_output_id")
            if source_id is not None and source_id not in available_outputs:
                return False
    return True


def _child_invocation_namespace(
    parent_namespace: str,
    step: FlowStep,
    *,
    iteration_id: str | None,
    case_colliding_step_ids: frozenset[str],
) -> str:
    suffix = str(iteration_id) if iteration_id is not None else "once"
    step_segment = step.step_id
    if step.step_id in case_colliding_step_ids:
        digest = hashlib.sha256(
            step.step_id.encode("utf-8")
        ).hexdigest()[:16]
        step_segment = f"{step_segment}.case-{digest}"
    return f"{parent_namespace}{step_segment}.{suffix}."

def _known_foreach_execution_status(
    step: FlowStep,
    *,
    outputs: dict[str, str],
    statuses: dict[str, str],
    flow_input: dict[str, Any],
    condition: bool | None,
    output_json: dict[str, bool] | None = None,
) -> str | None:
    """Return a provable foreach status without executing a step.

    Foreach without item filtering completes even for an empty collection.
    Item-filtered foreach is skipped only when every item is definitely
    rejected; one definitely accepted item suffices to prove completion.
    Unknown source data or conditions must stay unknown.
    """
    if step.foreach is None or condition is False:
        return None
    source_id = _foreach_output_source(step.foreach)
    if source_id is not None and source_id not in outputs:
        return None
    if not _when_uses_item(step.when):
        return "completed" if condition is True else None

    items = _foreach_items(step, outputs=outputs, flow_input=flow_input)
    iteration_ids = _iteration_ids(
        step, items=items, flow_input=flow_input,
    )
    saw_unknown = False
    for item, iteration_id in zip(items, iteration_ids):
        result = _evaluate_when(
            step.when, outputs=outputs, statuses=statuses,
            flow_input=flow_input, item=item, iteration_id=iteration_id,
            allow_unknown=True,
            output_json=output_json,
        )
        if result is True:
            return "completed"
        if result is None:
            saw_unknown = True
    return None if saw_unknown else "skipped"


def _check_concrete_output_target(
    step: FlowStep, *, workspace: Path, output: Path,
) -> None:
    # Existing ordinary JSON checkpoints follow the snapshot/verification
    # path. All other targets must pass the non-mutating overwrite checks.
    if step.response_format != "json" or step.overwrite_output or not output.exists():
        prepare_output_target(
            workspace, output, overwrite=step.overwrite_output,
            allow_missing_parent=True,
        )


def _capture_run_start_invocation(
    flow: FlowDefinition,
    *,
    workspace: Path,
    cache: dict[str, FlowDefinition],
    flow_input: dict[str, Any],
    namespace: str,
    snapshots: dict[str, _RunStartSnapshot],
    protected_paths: dict[str, Path],
    budget: _SubflowTraversalBudget,
    call_stack: tuple[str, ...] = (),
    reserved_inputs: dict[str, Path] | None = None,
    compact_markers: dict[str, bytes] | None = None,
    delete_invalid_checkpoints: bool = False,
    ancestor_gate_unknown: bool = False,
    config_loader: Callable[[Path | None], AppConfig] = load_config,
    admin_config_loader: Callable[[], AdminConfig] = load_admin_config,
) -> _FlowResultValue | None:
    _set_flow_diagnostic(
        phase="run-start-snapshot", flow=flow.source,
        namespace=namespace,
    )
    budget.consume(purpose="Run-Start-Planung")
    flow_key = _filesystem_path_key(flow.source)
    if flow_key in call_stack:
        raise ValueError("Cyclic subflow invocation detected.")
    if len(call_stack) >= MAX_SUBFLOW_DEPTH:
        raise ValueError(
            f"Maximum subflow depth of {MAX_SUBFLOW_DEPTH} exceeded."
        )

    if (not flow.retain_intermediate and compact_markers is not None):
        compact_result = compact_checkpoints.read_checkpoint(
            workspace, flow.source, namespace, flow_input, compact_markers,
            lambda path: _workspace_path(
                workspace, path, purpose="Preserved compact output", must_exist=True,
            ),
            flow_root=flow.flow_root, root_identity=invocation.current_identity.get(),
        )
        if compact_result is not None:
            return _FlowResultValue(compact_result.result, compact_result.is_json)

    next_stack = (*call_stack, flow_key)
    # Concrete nested inputs available from run-start checkpoints must be
    # protected before any step executes, including parent/sibling writers.
    if reserved_inputs is not None:
        _reserve_checkpoint_status_inputs(
            flow, workspace=workspace, flow_input=flow_input,
            reserved_inputs=reserved_inputs,
        )
    fingerprints: dict[tuple[str, str], bytes] = {}
    checkpoint_paths: dict[str, Path] = {}
    previous_output_fingerprints: dict[
        tuple[str, str],
        bytes | None,
    ] = {}
    available_outputs: dict[str, str] = {}
    output_json: dict[str, bool] = {}
    case_colliding_step_ids = _case_colliding_step_ids(
        flow,
        workspace=workspace,
    )

    def remember_checkpoint(
        step: FlowStep,
        output: Path,
        checkpoint: str,
    ) -> None:
        fingerprints[_checkpoint_snapshot_key(step, output)] = (
            _checkpoint_fingerprint(checkpoint)
        )
        key = _filesystem_path_key(output)
        checkpoint_paths[key] = output
        protected_paths[key] = output

    def snapshot_checkpoint(
        step: FlowStep, resolved_step: FlowStep | None, output: Path,
    ) -> str | None:
        try:
            checkpoint = _existing_json_checkpoint(
                resolved_step if resolved_step is not None else replace(step, output_schema=None),
                workspace=workspace,
                output=output,
            )
        except _CheckpointSchemaMismatch as exc:
            if not delete_invalid_checkpoints:
                raise
            # Protect the invalid file just like a valid checkpoint, but do
            # not expose its data to downstream startup planning.
            remember_checkpoint(step, output, exc.text)
            return None
        if checkpoint is not None:
            remember_checkpoint(step, output, checkpoint)
            # Semantic validation needs runtime inputs. Protect the file at
            # startup but do not expose unchecked data to downstream planning.
            if step.output_validator is not None:
                return None
        return checkpoint

    def remember_previous_output(
        step: FlowStep,
        output: Path,
    ) -> None:
        key = _checkpoint_snapshot_key(step, output)
        text = _existing_json_output(
            step,
            workspace=workspace,
            output=output,
            validate_output_schema=False,
        )
        if text is None:
            previous_output_fingerprints[key] = None
            return
        previous_output_fingerprints[key] = _checkpoint_fingerprint(text)
        path_key = _filesystem_path_key(output)
        checkpoint_paths[path_key] = output
        protected_paths[path_key] = output

    statuses: dict[str, str] = {}
    for step in flow.steps:
        # A known-false condition cannot own an active checkpoint in this run.
        for prior in flow.steps:
            if prior.step_id in available_outputs and prior.step_id not in statuses:
                statuses[prior.step_id] = "completed"
        # A prior unconditional outputless model step has a known completed
        # status even though it cannot contribute an output checkpoint.
        run_condition = _evaluate_when(
            step.when, outputs=available_outputs, statuses=statuses,
            flow_input=flow_input, allow_unknown=True,
            output_json=output_json,
        )
        if run_condition is False:
            statuses[step.step_id] = "skipped"
            continue
        # A checkpoint behind an unresolved gate can be fingerprinted for
        # possible later execution, but must not be published as an output.
        unknown_gate = run_condition is None
        if step.foreach is None:
            if run_condition is True:
                statuses[step.step_id] = "completed"
        else:
            foreach_status = _known_foreach_execution_status(
                step, outputs=available_outputs, statuses=statuses,
                flow_input=flow_input, condition=run_condition,
                output_json=output_json,
            )
            if foreach_status is not None:
                statuses[step.step_id] = foreach_status
                if foreach_status == "skipped":
                    continue
        _set_flow_diagnostic(
            phase="run-start-step", flow=flow.source,
            namespace=namespace, step=step.step_id,
        )
        if step.flow is not None:
            # A non-item conditional child cannot contribute a proven result
            # until its gate resolves. The live frontier protects possible
            # read inputs and reevaluates them as conditions become known.
            if unknown_gate and not _when_uses_item(step.when):
                continue
            if step.foreach is None:
                items = [None]
                iteration_ids: list[str | None] = [None]
            else:
                source_id = _foreach_output_source(step.foreach)
                if source_id is not None and source_id not in available_outputs:
                    continue
                items = _foreach_items(
                    step,
                    outputs=available_outputs,
                    flow_input=flow_input,
                )
                iteration_ids = _iteration_ids(
                    step,
                    items=items,
                    flow_input=flow_input,
                )
            if _when_uses_item(step.when):
                eligible = [
                    (element, iid) for element, iid in zip(items, iteration_ids)
                    if _evaluate_when(
                        step.when, outputs=available_outputs, statuses=statuses,
                        flow_input=flow_input, item=element, iteration_id=iid,
                        allow_unknown=True,
                        output_json=output_json,
                    ) is not False
                ]
                items = [element for element, _ in eligible]
                iteration_ids = [iid for _, iid in eligible]
                if not items:
                    statuses[step.step_id] = "skipped"
                    continue

            if not _subflow_inputs_resolvable_at_run_start(
                step,
                available_outputs=available_outputs,
            ):
                continue

            child = _load_subflow_definition(
                step,
                workspace=workspace,
                cache=cache,
            )
            _validate_subflow_interface(step, child)

            child_results: list[tuple[str, _FlowResultValue]] = []
            complete = True
            for item, iteration_id in zip(items, iteration_ids):
                _set_flow_diagnostic(
                    phase="run-start-subflow-inputs", flow=flow.source,
                    namespace=namespace, step=step.step_id,
                    iteration_id=iteration_id,
                )
                child_input = _render_subflow_inputs(
                    step,
                    item=item,
                    iteration_id=iteration_id,
                    outputs=available_outputs,
                    output_json=output_json,
                    flow_input=flow_input,
                )
                child_namespace = _child_invocation_namespace(
                    namespace,
                    step,
                    iteration_id=iteration_id,
                    case_colliding_step_ids=case_colliding_step_ids,
                )
                # A foreach item gate can remain unknown despite its item
                # being concrete (for example when it also references an
                # earlier model result). Capture possible checkpoint bytes
                # for resume, but do not permanently reserve this child's
                # inputs or treat its result as an executed branch.
                item_condition = _evaluate_when(
                    step.when, outputs=available_outputs, statuses=statuses,
                    flow_input=flow_input, item=item,
                    iteration_id=iteration_id, allow_unknown=True,
                    output_json=output_json,
                )
                child_result = _capture_run_start_invocation(
                    child,
                    workspace=workspace,
                    cache=cache,
                    flow_input=child_input,
                    namespace=child_namespace,
                    snapshots=snapshots,
                    protected_paths=protected_paths,
                    budget=budget,
                    reserved_inputs=(
                        reserved_inputs if item_condition is True else None
                    ),
                    call_stack=next_stack,
                    compact_markers=compact_markers,
                    delete_invalid_checkpoints=delete_invalid_checkpoints,
                    ancestor_gate_unknown=ancestor_gate_unknown or item_condition is not True,
                    config_loader=config_loader, admin_config_loader=admin_config_loader,
                )
                if item_condition is not True:
                    complete = False
                    continue
                _set_flow_diagnostic(
                    phase="run-start-subflow-result", flow=flow.source,
                    namespace=namespace, step=step.step_id,
                    iteration_id=iteration_id,
                )
                if child_result is None:
                    complete = False
                    continue
                child_results.append(
                    (
                        str(iteration_id) if iteration_id is not None else "once",
                        child_result,
                    )
                )

            if not complete:
                continue
            if step.foreach is None:
                if child_results:
                    result = child_results[0][1]
                    available_outputs[step.step_id] = result.text
                    output_json[step.step_id] = result.is_json
                continue

            parts: list[str] = []
            payload_bytes = 0
            for iteration_id, result in child_results:
                _set_flow_diagnostic(
                    phase="run-start-aggregate-subflow", flow=flow.source,
                    namespace=namespace, step=step.step_id,
                    iteration_id=iteration_id,
                )
                payload_bytes = _append_foreach_iteration(
                    step,
                    parts=parts,
                    payload_bytes=payload_bytes,
                    iteration_id=iteration_id,
                    answer=result.text,
                    answer_is_json=result.is_json,
                )
            available_outputs[step.step_id] = _finish_foreach_output(parts)
            output_json[step.step_id] = True
            continue

        if step.foreach is None:
            if step.output is None:
                continue
            output = _output_for_iteration(
                step,
                workspace=workspace,
                item=None,
                flow_input=flow_input,
            )
            if not (output is not None):
                raise AssertionError("Runtime invariant failed: output is not None")
            _set_flow_diagnostic(
                phase="run-start-checkpoint", flow=flow.source,
                namespace=namespace, step=step.step_id, output=output,
            )

            if not ancestor_gate_unknown and not unknown_gate:
                label_mode = _effective_step_label(step, flow=flow, workspace=workspace,
                    config_loader=config_loader, admin_config_loader=admin_config_loader)
                _check_ai_companion(step, workspace=workspace, output=output,
                    reserved_inputs=reserved_inputs or {}, mode=label_mode)
                _check_concrete_output_target(step, workspace=workspace, output=output)
            if _uses_previous_output(step):
                remember_previous_output(step, output)

            # An unresolved when-gate makes this a speculative checkpoint.
            # Record its bytes, but never evaluate runtime enum sources until
            # the step is known to execute. Inactive branches may legitimately
            # have missing or invalid enum inputs.
            resolved_step = (
                None if unknown_gate else _resolve_step_schema_enums(
                    step, outputs=available_outputs, flow_input=flow_input,
                    allow_unavailable=True,
                )
            )
            checkpoint = snapshot_checkpoint(step, resolved_step, output)
            if checkpoint is not None:
                if not unknown_gate and resolved_step is not None:
                    available_outputs[step.step_id] = checkpoint
                    output_json[step.step_id] = True
            continue

        source_id = _foreach_output_source(step.foreach)
        if source_id is not None and source_id not in available_outputs:
            if _uses_previous_output(step):
                raise ValueError(
                    f"previous_output of foreach step {step.step_id!r} "
                    "cannot be determined at run startup because its "
                    f"Source {source_id!r} not completely from "
                    "run-start checkpoints can be reconstructed."
                )
            continue

        items = _foreach_items(
            step,
            outputs=available_outputs,
            flow_input=flow_input,
        )
        iteration_ids = _iteration_ids(
            step,
            items=items,
            flow_input=flow_input,
        )
        if _when_uses_item(step.when):
            eligible: list[tuple[Any, str | None]] = []
            unresolved_item_gate = False
            for element, iid in zip(items, iteration_ids):
                item_condition = _evaluate_when(
                    step.when, outputs=available_outputs, statuses=statuses,
                    flow_input=flow_input, item=element, iteration_id=iid,
                    allow_unknown=True, output_json=output_json,
                )
                if item_condition is None:
                    unresolved_item_gate = True
                if item_condition is not False:
                    eligible.append((element, iid))
            items = [element for element, _ in eligible]
            iteration_ids = [iid for _, iid in eligible]
            # Without an item the condition is always unknown for item-gated
            # foreach. Once every *concrete* item was evaluated, only genuinely
            # unresolved gates should prevent snapshot output publication.
            unknown_gate = unresolved_item_gate
            if not items:
                statuses[step.step_id] = "skipped"
                continue

        outputs: list[Path | None] = []
        for item, iteration_id in zip(items, iteration_ids):
            _set_flow_diagnostic(
                phase="run-start-resolve-output", flow=flow.source,
                namespace=namespace, step=step.step_id,
                iteration_id=iteration_id,
            )
            output = _output_for_iteration(
                step,
                workspace=workspace,
                item=item,
                iteration_id=iteration_id,
                flow_input=flow_input,
            )
            outputs.append(output)

        label_mode = (_effective_step_label(step, flow=flow, workspace=workspace,
            config_loader=config_loader, admin_config_loader=admin_config_loader)
            if not ancestor_gate_unknown and not unknown_gate else "none")
        seen_output_keys: set[str] = set()
        for iteration_id, output in zip(iteration_ids, outputs):
            _set_flow_diagnostic(
                phase="run-start-check-output-path", flow=flow.source,
                namespace=namespace, step=step.step_id,
                iteration_id=iteration_id, output=output,
            )
            if output is None:
                continue
            key = _filesystem_path_key(output)
            if key in seen_output_keys:
                raise ValueError(
                    f"Step {step.step_id!r} produces for multiple "
                    "foreach items nonunique output paths."
                )
            seen_output_keys.add(key)
            if not ancestor_gate_unknown and not unknown_gate:
                _check_ai_companion(step, workspace=workspace, output=output,
                    reserved_inputs=reserved_inputs or {}, mode=label_mode)
                _check_concrete_output_target(step, workspace=workspace, output=output)

        if _uses_previous_output(step):
            for iteration_id, output in zip(iteration_ids, outputs):
                if not (output is not None):
                    raise AssertionError("Runtime invariant failed: output is not None")
                _set_flow_diagnostic(
                    phase="run-start-previous-output", flow=flow.source,
                    namespace=namespace, step=step.step_id,
                    iteration_id=iteration_id, output=output,
                )
                remember_previous_output(step, output)

        if not items:
            if not unknown_gate:
                available_outputs[step.step_id] = _finish_foreach_output([])
                output_json[step.step_id] = True
            continue

        if (
            step.output is None
            or step.overwrite_output
            or step.response_format != "json"
        ):
            continue

        parts: list[str] = []
        payload_bytes = 0
        complete = True
        for item, iteration_id, output in zip(items, iteration_ids, outputs):
            if not (iteration_id is not None):
                raise AssertionError("Runtime invariant failed: iteration_id is not None")
            if not (output is not None):
                raise AssertionError("Runtime invariant failed: output is not None")
            _set_flow_diagnostic(
                phase="run-start-checkpoint", flow=flow.source,
                namespace=namespace, step=step.step_id,
                iteration_id=iteration_id, output=output,
            )
            # A foreach gate may still depend on unavailable model data.
            # Only validate bindings when the selected branch is established;
            # speculative checkpoints remain fingerprinted, not published.
            resolved_step = (
                None if unknown_gate else _resolve_step_schema_enums(
                    step, outputs=available_outputs, flow_input=flow_input,
                    item=item, allow_unavailable=True,
                )
            )
            checkpoint = snapshot_checkpoint(step, resolved_step, output)
            if checkpoint is None:
                complete = False
                continue
            if resolved_step is None:
                complete = False
            if complete:
                payload_bytes = _append_foreach_iteration(
                    step,
                    parts=parts,
                    payload_bytes=payload_bytes,
                    iteration_id=iteration_id,
                    answer=checkpoint,
                )

        if complete and not unknown_gate:
            available_outputs[step.step_id] = _finish_foreach_output(parts)
            output_json[step.step_id] = True

    _set_flow_diagnostic(
        phase="run-start-save-snapshot", flow=flow.source,
        namespace=namespace,
    )
    snapshot = _RunStartSnapshot(
        checkpoint_fingerprints=fingerprints,
        checkpoint_paths=tuple(checkpoint_paths.values()),
        previous_output_fingerprints=previous_output_fingerprints,
        available_outputs=dict(available_outputs),
        output_json=dict(output_json),
    )
    snapshots[namespace] = snapshot

    if flow.result is None:
        return None
    # A fallback cannot be made visible before the primary is resolved.
    # Otherwise a parent may eagerly plan foreach output paths using a
    # provisional fallback which the primary will later supersede.
    primary_match = _FOREACH.fullmatch(flow.result)
    if not (primary_match is not None):
        raise AssertionError("Runtime invariant failed: primary_match is not None")
    if primary_match.group(1) not in available_outputs:
        return None
    try:
        return _flow_result_value(flow, available_outputs, output_json)
    except ValueError:
        return None



def _snapshot_dynamic_checkpoint_candidates(
    *,
    workspace: Path,
    cache: dict[str, FlowDefinition],
    known_checkpoint_fingerprints: dict[str, bytes] | None = None,
    max_snapshot_bytes: int = MAX_DYNAMIC_CHECKPOINT_TOTAL_BYTES,
    max_candidates: int = MAX_DYNAMIC_CHECKPOINT_CANDIDATES,
) -> tuple[dict[tuple[str, str, str], bytes], tuple[Path, ...]]:
    """Snapshot startup JSON outputs, scoped to their declaring flow/step.

    File fingerprints are only available to the exact dynamic output template
    that declared them. A different (including static) step must never adopt
    those files merely because it resolves to the same path.
    """
    fingerprints: dict[tuple[str, str, str], bytes] = {}
    paths: dict[str, Path] = {}
    known_fingerprints = known_checkpoint_fingerprints or {}
    # Combine identical search templates while retaining all declaring owners.
    owners_by_template: dict[str, list[tuple[str, str]]] = {}
    # A child with late-bound inputs can still declare a *static* checkpoint.
    # Capture exact paths separately, never through a dynamic wildcard.
    static_by_path: dict[str, tuple[Path, list[tuple[str, str]]]] = {}
    for flow in cache.values():
        for step in flow.steps:
            if (
                step.flow is not None
                or step.output is None
                or step.response_format != "json"
                or step.overwrite_output
            ):
                continue
            template_path = Path(step.output)
            if template_path.is_absolute():
                try:
                    template_path = template_path.relative_to(workspace)
                except ValueError:
                    continue
            owner = (_filesystem_path_key(flow.source), step.step_id)
            if not _DYNAMIC_VALUE_EXPR.search(step.output):
                # Foreach outputs with a constant path have no unique
                # invocation identity; exclude them from static snapshots.
                if step.foreach is not None:
                    continue
                try:
                    exact_path = _workspace_path(
                        workspace, template_path,
                        purpose="Static JSON checkpoint candidate",
                        must_exist=False,
                    )
                    # The workspace itself is a directory, not a valid
                    # output file. Without this guard the parent traversal
                    # would walk above workspace and loop forever at root.
                    if exact_path == workspace:
                        continue
                    ancestor = exact_path.parent
                    while ancestor != workspace:
                        if ancestor == ancestor.parent:
                            raise ValueError("Checkpoint parent escapes workspace.")
                        if path_entry_is_symlink_or_reparse(ancestor):
                            raise ValueError("Unsafe checkpoint parent.")
                        ancestor = ancestor.parent
                except (OSError, ValueError):
                    continue
                path_key = _filesystem_path_key(exact_path)
                if path_key not in static_by_path:
                    static_by_path[path_key] = (exact_path, [])
                static_by_path[path_key][1].append(owner)
                continue
            template = template_path.as_posix()
            owners_by_template.setdefault(template, []).append(owner)

    # A busy flow can have many dynamic templates under the same state
    # directory. Walking that directory once per template repeatedly counts
    # unrelated files and exhausts the candidate limit even for a modest
    # number of real checkpoint files. Group templates by their search root.
    patterns_by_root: dict[
        str, tuple[Path, list[tuple[re.Pattern[str], list[tuple[str, str]]]]]
    ] = {}
    case_insensitive = _filesystem_is_case_insensitive(workspace)
    for template, declaring_steps in owners_by_template.items():
        # Dynamic values may contain separators. Keep the same conservative
        # static-prefix root and full-template matching rules as before.
        matches = list(_DYNAMIC_VALUE_EXPR.finditer(template))
        first_prefix = template[:matches[0].start()]
        if first_prefix.endswith("/"):
            root = first_prefix.rstrip("/") or "."
        else:
            root = first_prefix.rpartition("/")[0] or "."
        search_root = _workspace_path(
            workspace,
            root,
            purpose="Directory for dynamic JSON checkpoints",
            must_exist=False,
        )
        if not search_root.is_dir():
            continue

        regex_parts: list[str] = []
        cursor = 0
        for match in matches:
            regex_parts.append(re.escape(template[cursor:match.start()]))
            regex_parts.append("(?s:.*?)")
            cursor = match.end()
        regex_parts.append(re.escape(template[cursor:]))
        matches_template = re.compile(
            r"\A" + "".join(regex_parts) + r"\Z",
            re.IGNORECASE if case_insensitive else 0,
        )
        root_key = _filesystem_path_key(search_root)
        if root_key not in patterns_by_root:
            patterns_by_root[root_key] = (search_root, [])
        patterns_by_root[root_key][1].append(
            (matches_template, declaring_steps)
        )

    # Also deduplicate entries when different template roots overlap (e.g.
    # state/ and state/concepts/). Preserve the global resource limit for
    # DISTINCT examined filesystem entries, including unrelated entries.
    examined_paths: set[str] = set()
    total_bytes = 0
    content_fingerprints: dict[str, bytes] = dict(known_fingerprints)
    dynamic_owners_by_path: dict[str, set[tuple[str, str]]] = {}
    for search_root, patterns in patterns_by_root.values():
        for directory, subdirectories, filenames in os.walk(
            search_root, followlinks=False
        ):
            folder = Path(directory)
            for entry in (
                folder,
                *(folder / dirname for dirname in subdirectories),
                *(folder / filename for filename in filenames),
            ):
                # Count directory ENTRIES, not resolved targets: many
                # symlinks to a single file must still consume the budget.
                # abspath/normpath are lexical here (unlike Path.resolve).
                key = os.path.normpath(os.path.abspath(entry))
                if case_insensitive:
                    key = key.casefold()
                if key not in examined_paths:
                    examined_paths.add(key)
                    if len(examined_paths) > max_candidates:
                        raise ValueError(
                            "Too many distinct dynamic JSON checkpoint "
                            "candidates at run startup: "
                            f"{len(examined_paths)} examined entries "
                            f"(limit {max_candidates}, last entry {entry}). "
                            "Set [checkpoint].max_candidates in the root "
                            "Flow TOML (up to 200000)."
                        )

            # Never follow symlinks or Windows reparse points.
            safe_subdirectories = []
            for dirname in subdirectories:
                try:
                    if not path_entry_is_symlink_or_reparse(folder / dirname):
                        safe_subdirectories.append(dirname)
                except OSError:
                    continue
            subdirectories[:] = safe_subdirectories

            for filename in filenames:
                candidate = folder / filename
                if is_sidecar(candidate):
                    continue
                relative = candidate.relative_to(workspace).as_posix()
                declaring_steps: list[tuple[str, str]] = []
                for matcher, owners in patterns:
                    if matcher.fullmatch(relative):
                        declaring_steps.extend(owners)
                if not declaring_steps:
                    continue

                try:
                    path = _workspace_path(
                        workspace,
                        candidate,
                        purpose="Dynamischer JSON-Checkpoint",
                        must_exist=True,
                    )
                except ValueError:
                    continue
                key = _filesystem_path_key(path)
                # Keep template/declaring-step ownership strict. An unrelated
                # step (including a static-output step) must not adopt a
                # checkpoint merely because its path happens to coincide.
                fingerprint = content_fingerprints.get(key)
                if fingerprint is None:
                    try:
                        size = path.stat().st_size
                    except OSError:
                        continue
                    if size > MAX_STRUCTURED_OUTPUT_BYTES:
                        continue
                    total_bytes += size
                    if total_bytes > max_snapshot_bytes:
                        raise ValueError(
                            "Run-Start-Checkpoint-Budget exceeded: "
                            f"{total_bytes} bytes of dynamic JSON checkpoints "
                            f"(limit {max_snapshot_bytes} bytes, "
                            f"last file {path}). Set [checkpoint].max_snapshot_bytes "
                            "in the root Flow TOML (up to 1000000000)."
                        )
                    try:
                        content = read_existing_output_text(
                            workspace,
                            path,
                            max_bytes=MAX_STRUCTURED_OUTPUT_BYTES,
                        )
                    except (OSError, ValueError):
                        continue
                    fingerprint = _checkpoint_fingerprint(content)
                    content_fingerprints[key] = fingerprint
                    paths[key] = path
                for flow_key, step_id in dict.fromkeys(declaring_steps):
                    fingerprints[(flow_key, step_id, key)] = fingerprint
                    dynamic_owners_by_path.setdefault(key, set()).add(
                        (flow_key, step_id)
                    )

    # Snapshot declaration-owned static JSON files that could not be reached
    # during startup planning. Never adopt a conflicting declaration, an
    # already-snapshotted output of another invocation, or a file created
    # after startup.
    for key, (candidate, owners) in static_by_path.items():
        if (len(set(owners)) != 1
                or key in known_fingerprints
                or key in dynamic_owners_by_path):
            continue
        if not candidate.is_file():
            continue
        lexical_key = os.path.normpath(os.path.abspath(candidate))
        if case_insensitive:
            lexical_key = lexical_key.casefold()
        if lexical_key not in examined_paths:
            examined_paths.add(lexical_key)
            if len(examined_paths) > max_candidates:
                raise ValueError(
                    "Too many distinct dynamic JSON checkpoint candidates "
                    f"at run startup: {len(examined_paths)} examined entries "
                    f"(limit {max_candidates}, last entry {candidate})."
                )
        try:
            size = candidate.stat().st_size
        except OSError:
            continue
        if size > MAX_STRUCTURED_OUTPUT_BYTES:
            continue
        total_bytes += size
        if total_bytes > max_snapshot_bytes:
            raise ValueError(
                "Run-Start-Checkpoint-Budget exceeded: "
                f"{total_bytes} bytes of JSON checkpoints "
                f"(limit {max_snapshot_bytes} bytes, last file {candidate})."
            )
        try:
            content = read_existing_output_text(
                workspace, candidate, max_bytes=MAX_STRUCTURED_OUTPUT_BYTES,
            )
        except (OSError, ValueError):
            continue
        fingerprint = _checkpoint_fingerprint(content)
        flow_key, step_id = owners[0]
        fingerprints[(flow_key, step_id, key)] = fingerprint
        paths[key] = candidate

    return fingerprints, tuple(paths.values())


def _run_start_fingerprint(
    step: FlowStep,
    output: Path,
    local: dict[tuple[str, str], bytes],
    dynamic: dict[tuple[str, str, str], bytes] | None,
    *,
    flow_source: Path,
) -> bytes | None:
    known = local.get(_checkpoint_snapshot_key(step, output))
    if known is not None:
        return known
    if (
        step.response_format != "json"
        or step.overwrite_output
        or step.output is None
    ):
        return None
    return (dynamic or {}).get(
        (_filesystem_path_key(flow_source), step.step_id, _filesystem_path_key(output))
    )


def _capture_run_start_snapshots(
    *,
    workspace: Path,
    root_flow: FlowDefinition,
    cache: dict[str, FlowDefinition],
    reserved_inputs: dict[str, Path] | None = None,
    compact_markers: dict[str, bytes] | None = None,
    delete_invalid_checkpoints: bool = False,
    flow_input: dict[str, Any] | None = None,
    config_loader: Callable[[Path | None], AppConfig] = load_config,
    admin_config_loader: Callable[[], AdminConfig] = load_admin_config,
) -> tuple[
    dict[str, _RunStartSnapshot],
    tuple[Path, ...],
]:
    snapshots: dict[str, _RunStartSnapshot] = {}
    protected_paths: dict[str, Path] = {}
    _capture_run_start_invocation(
        root_flow,
        workspace=workspace,
        cache=cache,
        flow_input=flow_input or {},
        namespace="",
        snapshots=snapshots,
        protected_paths=protected_paths,
        budget=_SubflowTraversalBudget(),
        reserved_inputs=reserved_inputs,
        compact_markers=compact_markers,
        delete_invalid_checkpoints=delete_invalid_checkpoints,
        config_loader=config_loader, admin_config_loader=admin_config_loader,
    )
    return snapshots, tuple(protected_paths.values())


_FOREACH_AGGREGATE_PREFIX = '{"iterations":['
_FOREACH_AGGREGATE_SUFFIX = "]}"


def _serialize_foreach_iteration(
    step: FlowStep,
    *,
    iteration_id: str,
    answer: str,
    answer_is_json: bool | None = None,
) -> str:
    value: Any = answer
    should_parse_json = (
        answer_is_json
        if answer_is_json is not None
        else step.response_format == "json"
    )
    if should_parse_json:
        value = _parse_structured_output(
            answer,
            step_id=step.step_id,
        )
    return _json_dumps_preserving_numbers(
        {
            "id": iteration_id,
            "output": value,
        }
    )


def _append_foreach_iteration(
    step: FlowStep,
    *,
    parts: list[str],
    payload_bytes: int,
    iteration_id: str,
    answer: str,
    answer_is_json: bool | None = None,
) -> int:
    fragment = _serialize_foreach_iteration(
        step,
        iteration_id=iteration_id,
        answer=answer,
        answer_is_json=answer_is_json,
    )
    fragment_bytes = len(fragment.encode("utf-8"))
    separator_bytes = 1 if parts else 0
    next_payload_bytes = (
        payload_bytes
        + separator_bytes
        + fragment_bytes
    )
    total_bytes = (
        len(_FOREACH_AGGREGATE_PREFIX.encode("utf-8"))
        + next_payload_bytes
        + len(_FOREACH_AGGREGATE_SUFFIX.encode("utf-8"))
    )
    if total_bytes > MAX_STRUCTURED_OUTPUT_BYTES:
        raise ValueError(
            f"Aggregated output of step {step.step_id!r} exceeds "
            f"the JSON limit of {MAX_STRUCTURED_OUTPUT_BYTES} Bytes."
        )
    parts.append(fragment)
    return next_payload_bytes


def _finish_foreach_output(parts: list[str]) -> str:
    return (
        _FOREACH_AGGREGATE_PREFIX
        + ",".join(parts)
        + _FOREACH_AGGREGATE_SUFFIX
    )


def _foreach_items(
    step: FlowStep,
    *,
    outputs: dict[str, Any],
    flow_input: dict[str, Any],
) -> list[Any]:
    if step.foreach is None:
        return [None]

    input_match = _INPUT_FOREACH.fullmatch(step.foreach)
    if input_match is not None:
        items = _lookup(
            flow_input,
            input_match.group(1),
            label="Flow-Input",
        )
    else:
        match = _FOREACH.fullmatch(step.foreach)
        if not (match is not None):
            raise AssertionError("Runtime invariant failed: match is not None")
        source_id, path = match.groups()
        if source_id not in outputs:
            raise ValueError(
                f"foreach source {source_id!r} besitzt keinen "
                "available output."
            )
        parsed = _parse_structured_output(
            outputs[source_id],
            step_id=source_id,
        )
        items = _lookup(
            parsed,
            path,
            label=f"Output of step {source_id!r}",
        )
    if not isinstance(items, list):
        raise ValueError(
            f"foreach source {step.foreach!r} is not a list."
        )
    # Lightweight FlowStep test doubles predate the optional field;
    # preserve the same conservative default for those callers.
    limit = getattr(step, "max_foreach_items", MAX_FOREACH_ITEMS)
    if len(items) > limit:
        raise ValueError(
            f"foreach source contains {len(items)} items; "
            f"at most {limit} "
            "(configured via [limits].max_foreach_items)."
        )
    return items


def _resolve_config(
    step: FlowStep,
    *,
    flow_dir: Path,
) -> Path:
    if step.config is None:
        return default_config_file()
    path = step.config.expanduser()
    if path.is_absolute():
        return path
    return flow_dir / path


def _json_input_items(
    selector: str,
    *,
    flow_input: dict[str, Any],
    item: Any,
) -> list[Any]:
    """Expand a bounded, explicit input.scans[].output.chunks[] selector."""
    parts = selector.split("[]")
    head = parts[0]
    root, _, field = head.partition(".")
    source = flow_input if root == "input" else item
    values = [_lookup(source, field, label="json_inputs.iterate")]
    for index, segment in enumerate(parts[:-1]):
        if index > 0:
            nested = segment.lstrip(".")
            values = [
                _lookup(value, nested, label="json_inputs.iterate")
                if nested else value
                for value in values
            ]
        next_values: list[Any] = []
        for value in values:
            if not isinstance(value, list):
                raise ValueError(
                    f"json_inputs.iterate {selector!r} requires lists."
                )
            if len(next_values) + len(value) > MAX_JSON_INPUT_FILES:
                raise ValueError(
                    f"json_inputs.iterate exceeds {MAX_JSON_INPUT_FILES} Dateien."
                )
            next_values.extend(value)
        values = next_values
    return values


def _render_json_input_path(
    template: str,
    *,
    flow_input: dict[str, Any],
    item: Any,
    iteration_id: str | None,
    each: Any,
) -> str:
    def replace(match: re.Match[str]) -> str:
        expr = match.group(0)
        if expr.startswith("${each"):
            field = expr[6:-1].lstrip(".")
            value = _lookup(each, field or None, label="json_inputs.each")
        else:
            dynamic = _DYNAMIC_VALUE_EXPR.fullmatch(expr)
            if not (dynamic is not None):
                raise AssertionError("Runtime invariant failed: dynamic is not None")
            value = _dynamic_value(
                dynamic,
                item=item,
                iteration_id=iteration_id,
                conversation_item=None,
                previous_output=None,
                outputs={},
                flow_input=flow_input,
            )
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            raise ValueError(
                "json_inputs.path may contain only Strings or Ganzzahlen einsetzen."
            )
        return str(value)

    rendered = _JSON_INPUT_TEMPLATE.sub(replace, template)
    if "${" in rendered:
        raise ValueError("json_inputs.path contains unresolved placeholders.")
    return rendered


def _resolve_json_inputs(
    step: FlowStep,
    *,
    workspace: Path,
    flow_input: dict[str, Any],
    item: Any,
    iteration_id: str | None,
    completed_json_outputs: dict[str, bytes],
) -> dict[str, str]:
    """Read only completed JSON outputs of prior steps; never invoke OS tools."""
    result: dict[str, str] = {}
    total_bytes = 0
    total_files = 0
    for name, spec in (step.json_inputs or {}).items():
        elements = (
            _json_input_items(spec.iterate, flow_input=flow_input, item=item)
            if spec.iterate is not None
            else [None]
        )
        records: list[Any] = []
        for element in elements:
            total_files += 1
            if total_files > MAX_JSON_INPUT_FILES:
                raise ValueError(
                    f"json_inputs exceeds {MAX_JSON_INPUT_FILES} Dateien."
                )
            rendered = _render_json_input_path(
                spec.path,
                flow_input=flow_input,
                item=item,
                iteration_id=iteration_id,
                each=element,
            )
            path = _workspace_path(
                workspace,
                Path(rendered),
                purpose=f"JSON input {name!r} for step {step.step_id!r}",
                must_exist=True,
            )
            expected = completed_json_outputs.get(_filesystem_path_key(path))
            if expected is None:
                raise ValueError(
                    f"JSON input {name!r} may reference only a completed "
                    f"flow JSON output: {path}"
                )
            raw = read_existing_output_text(
                workspace,
                path,
                max_bytes=MAX_STRUCTURED_OUTPUT_BYTES,
            )
            if _checkpoint_fingerprint(raw) != expected:
                raise ValueError(
                    f"JSON input {name!r} was modified after creation: "
                    f"{path}"
                )
            total_bytes += len(raw.encode("utf-8"))
            if total_bytes > MAX_JSON_INPUT_TOTAL_BYTES:
                raise ValueError(
                    f"json_inputs exceeds the total limit of "
                    f"{MAX_JSON_INPUT_TOTAL_BYTES} Bytes."
                )
            records.append(_parse_structured_output(raw, step_id=step.step_id))
        value = records if spec.iterate is not None else records[0]
        result[name] = _json_dumps_preserving_numbers(value)
    return result


def _render_prompt_file(
    step: FlowStep,
    *,
    workspace: Path,
    prompt_file: Path,
    item: Any,
    iteration_id: str | None,
    conversation_item: Any,
    previous_output: Any,
    outputs: dict[str, str],
    flow_input: dict[str, Any],
    final_prompt: bool = False,
    json_input_values: dict[str, str] | None = None,
) -> str:
    prompt_path = _flow_resource_path(
        step.flow_root or workspace,
        prompt_file,
        purpose=(
            f"Finale Conversation-Prompt file for step {step.step_id!r}"
            if final_prompt
            else f"Prompt file for step {step.step_id!r}"
        ),
        must_exist=True,
    )
    prompt = prepare_prompt_file(step.flow_root or workspace, prompt_path)
    template = PromptTemplate.parse(prompt.content)
    values: dict[str, str] = {}
    for name in template.variables:
        if name in (json_input_values or {}):
            values[name] = json_input_values[name]
            continue
        if name in step.variables:
            raw = step.variables[name]
        elif name in step.global_variables:
            raw = step.global_variables[name]
        else:
            raise ValueError(
                f"Step {step.step_id!r} does not set prompt variable {name!r}."
            )
        if final_prompt and _CONVERSATION_ITEM_EXPR.search(raw):
            raise ValueError(
                f"Final conversation prompt for step {step.step_id!r} "
                f"kann Variable {name!r} with ${{conversation.item...}} "
                "."
            )
        values[name] = _render_dynamic_text(
            raw,
            item=item,
            iteration_id=iteration_id,
            conversation_item=conversation_item,
            previous_output=previous_output,
            outputs=outputs,
            flow_input=flow_input,
        )
    rendered = template.render(values)
    if not rendered or rendered.isspace():
        raise ValueError(
            f"Gerenderter Prompt for step {step.step_id!r} must not be empty."
        )
    if is_local_agent_command(rendered):
        raise ValueError(
            f"Gerenderter Prompt for step {step.step_id!r} "
            "must not be a local agent command."
        )
    return rendered


def _prompt_for_iteration(
    step: FlowStep,
    *,
    workspace: Path,
    item: Any,
    iteration_id: str | None = None,
    conversation_item: Any = None,
    previous_output: Any = None,
    outputs: dict[str, str] | None = None,
    flow_input: dict[str, Any] | None = None,
    json_input_values: dict[str, str] | None = None,
) -> str:
    if not (step.prompt_file is not None):
        raise AssertionError("Runtime invariant failed: step.prompt_file is not None")
    return _render_prompt_file(
        step,
        workspace=workspace,
        prompt_file=step.prompt_file,
        item=item,
        iteration_id=iteration_id,
        conversation_item=conversation_item,
        previous_output=previous_output,
        outputs=outputs or {},
        flow_input=flow_input or {},
        json_input_values=json_input_values,
    )


def _conversation_prompts_for_iteration(
    step: FlowStep,
    *,
    workspace: Path,
    outputs: dict[str, str],
    item: Any,
    iteration_id: str | None,
    previous_output: Any,
    flow_input: dict[str, Any],
    json_input_values: dict[str, str] | None = None,
) -> tuple[str, ...] | None:
    conversation_items = _conversation_items_for_iteration(
        step,
        outputs=outputs,
        item=item,
    )
    if conversation_items is None:
        return None
    prompts = [
        _prompt_for_iteration(
            step,
            workspace=workspace,
            item=item,
            iteration_id=iteration_id,
            conversation_item=conversation_item,
            previous_output=previous_output,
            outputs=outputs,
            flow_input=flow_input,
            json_input_values=json_input_values,
        )
        for conversation_item in conversation_items
    ]
    if step.conversation_final_prompt_file is not None:
        prompts.append(
            _render_prompt_file(
                step,
                workspace=workspace,
                prompt_file=step.conversation_final_prompt_file,
                item=item,
                iteration_id=iteration_id,
                conversation_item=None,
                previous_output=previous_output,
                outputs=outputs,
                flow_input=flow_input,
                final_prompt=True,
                json_input_values=json_input_values,
            )
        )
    return tuple(prompts)


def _contexts_for_step(
    step: FlowStep,
    *,
    workspace: Path,
) -> tuple[Path, ...]:
    return tuple(
        _workspace_path(
            workspace,
            context_file,
            purpose=f"Context file for step {step.step_id!r}",
            must_exist=True,
        )
        for context_file in step.context_files
    )


def _output_for_iteration(
    step: FlowStep,
    *,
    workspace: Path,
    item: Any,
    iteration_id: str | None = None,
    flow_input: dict[str, Any] | None = None,
) -> Path | None:
    if step.output is None:
        return None

    rendered = (
        _render_iteration_text(
            step.output,
            item=item,
            iteration_id=iteration_id,
        )
        if step.foreach is not None
        else step.output
    )
    rendered = _render_input_text(rendered, flow_input or {})
    path = Path(rendered)
    if is_sidecar(path):
        raise ValueError("The .ai-meta.json suffix is reserved for AI output metadata.")
    return _workspace_path(
        workspace,
        path,
        purpose=f"Output file for step {step.step_id!r}",
        must_exist=False,
    )


def _load_subflow_definition(
    step: FlowStep,
    *,
    workspace: Path,
    cache: dict[str, FlowDefinition],
) -> FlowDefinition:
    path = _resolve_subflow_path(
        step,
        workspace=workspace,
    )
    key = _filesystem_path_key(path)
    cached = cache.get(key)
    if cached is not None:
        return cached
    child = load_flow(path, workspace=workspace, **({"flow_root": step.flow_root} if step.flow_root is not None else {}))
    cache[key] = child
    return child


def _validate_subflow_interface(
    step: FlowStep,
    child: FlowDefinition,
) -> None:
    if child.result is None:
        raise ValueError(
            f"Subflow {child.source} requires a root-level result, "
            f"because it is invoked by step {step.step_id!r}."
        )
    expected = set(child.inputs)
    provided = set(step.flow_input)
    missing = sorted(expected - provided)
    unknown = sorted(provided - expected)
    if missing or unknown:
        parts: list[str] = []
        if missing:
            parts.append("missing: " + ", ".join(missing))
        if unknown:
            parts.append("unknown: " + ", ".join(unknown))
        raise ValueError(
            f"Inputs for subflow step {step.step_id!r} do not match "
            f"{child.source} ({'; '.join(parts)})."
        )


def _collect_reserved_flow_input_paths(
    flow: FlowDefinition,
    *,
    workspace: Path,
    cache: dict[str, FlowDefinition],
    stack: tuple[str, ...] = (),
    budget: _SubflowTraversalBudget | None = None,
    conditional_ancestor: bool = False,
) -> dict[str, Path]:
    traversal_budget = budget or _SubflowTraversalBudget()
    traversal_budget.consume(purpose="Eingabe-Validierung")
    key = _filesystem_path_key(flow.source)
    if key in stack:
        chain = " -> ".join((*stack, key))
        raise ValueError(f"Cyclic subflow invocation detected: {chain}")
    if len(stack) >= MAX_SUBFLOW_DEPTH:
        raise ValueError(
            f"Maximum subflow depth of {MAX_SUBFLOW_DEPTH} exceeded."
        )

    reserved = _reserved_flow_input_paths(
        flow, workspace=workspace,
        reserve_checkpoint_inputs=not conditional_ancestor,
    )
    next_stack = (*stack, key)
    for step in flow.steps:
        if step.flow is None:
            continue
        _set_flow_diagnostic(
            phase="validate-reserved-subflow", flow=flow.source,
            step=step.step_id,
        )
        child = _load_subflow_definition(
            step,
            workspace=workspace,
            cache=cache,
        )
        _validate_subflow_interface(step, child)
        reserved.update(
            _collect_reserved_flow_input_paths(
                child,
                workspace=workspace,
                cache=cache,
                stack=next_stack,
                budget=traversal_budget,
                conditional_ancestor=(
                    conditional_ancestor
                    or step.when is not None
                    or step.foreach is not None
                ),
            )
        )
    return reserved


def _flow_result_value(
    flow: FlowDefinition,
    outputs: dict[str, str],
    output_json: dict[str, bool],
) -> _FlowResultValue | None:
    if flow.result is None:
        return None
    value: Any = None
    is_found = False
    source_id = ""
    for selector in (flow.result, flow.result_fallback):
        if selector is None:
            continue
        match = _FOREACH.fullmatch(selector)
        if not (match is not None):
            raise AssertionError("Runtime invariant failed: match is not None")
        source_id, path = match.groups()
        if source_id not in outputs:
            continue
        text = outputs[source_id]
        if path is None:
            is_json_output = output_json.get(source_id, False)
            # A JSON-null whole-step output is an absent primary result,
            # unlike the literal "null" of a plain-text step.
            if (is_json_output
                    and _parse_structured_output(text, step_id=source_id) is None):
                continue
            return _FlowResultValue(text=text, is_json=is_json_output)
        parsed = _parse_structured_output(text, step_id=source_id)
        try:
            value = _lookup(
                parsed, path, label=f"Result of flow {flow.source}",
            )
        except ValueError:
            continue
        if value is not None:
            is_found = True
            break
    if not is_found:
        raise ValueError(f"No available flow result selector for {flow.source}.")
    is_json = isinstance(value, _JsonNumber) or not isinstance(value, str)
    return _FlowResultValue(
        text=_json_dumps_preserving_numbers(value)
        if isinstance(value, (dict, list, bool, int, float, _JsonNumber))
        or value is None
        else str(value),
        is_json=is_json,
    )


def _render_subflow_inputs(
    step: FlowStep,
    *,
    item: Any,
    iteration_id: str | None,
    outputs: dict[str, str],
    output_json: dict[str, bool],
    flow_input: dict[str, Any],
) -> dict[str, Any]:
    return {
        name: _render_flow_input_value(
            value,
            item=item,
            iteration_id=iteration_id,
            outputs=outputs,
            output_json=output_json,
            flow_input=flow_input,
        )
        for name, value in step.flow_input.items()
    }


def validate_flow(
    flow: FlowDefinition,
    *,
    workspace: Path,
    config_loader: Callable[[Path | None], AppConfig] = load_config,
    admin_config_loader: Callable[[], AdminConfig] = load_admin_config,
    _cache: dict[str, FlowDefinition] | None = None,
    _stack: tuple[str, ...] = (),
    _inherited_excluded_paths: tuple[Path, ...] = (),
    _budget: _SubflowTraversalBudget | None = None,
    _planned_static_outputs: dict[str, str] | None = None,
    _all_reserved_inputs: dict[str, Path] | None = None,
    _compact_ancestor: bool = False,
    delete_invalid_checkpoints: bool = False,
    flow_input: dict[str, Any] | None = None,
) -> None:
    if flow_input is not None:
        # Concrete validation is only for the public entry invocation. Recursive
        # interface checks remain structural until their inputs are resolvable.
        inputs = invocation.validate_inputs(flow.inputs, flow_input, defaults=flow.input_defaults)
        resolved_workspace = workspace.expanduser().resolve()
        token = invocation.current_identity.set(invocation.identity(flow.source, flow.flow_root, resolved_workspace, inputs))
        try:
            cache: dict[str, FlowDefinition] = {}
            validate_flow(flow, workspace=resolved_workspace, config_loader=config_loader,
                          admin_config_loader=admin_config_loader, _cache=cache,
                          delete_invalid_checkpoints=delete_invalid_checkpoints)
            reserved = _collect_reserved_flow_input_paths(flow, workspace=resolved_workspace, cache=cache)
            compact_markers = (
                compact_checkpoints.snapshot_markers(resolved_workspace)
                if any(not entry.retain_intermediate for entry in cache.values()) else None
            )
            snapshots, _ = _capture_run_start_snapshots(
                workspace=resolved_workspace, root_flow=flow, cache=cache,
                reserved_inputs=reserved, flow_input=inputs,
                compact_markers=compact_markers,
                delete_invalid_checkpoints=delete_invalid_checkpoints,
                config_loader=config_loader, admin_config_loader=admin_config_loader,
            )
            _preflight_concrete_invocation_outputs(
                flow, workspace=resolved_workspace, flow_input=inputs,
                cache=cache, reserved_inputs=reserved, claimed_outputs={},
                namespace="", budget=_SubflowTraversalBudget(),
                run_start_snapshots=snapshots, compact_markers=compact_markers,
                config_loader=config_loader, admin_config_loader=admin_config_loader,
            )
        finally:
            invocation.current_identity.reset(token)
        return
    _set_flow_diagnostic(phase="validate-flow", flow=flow.source)
    workspace = workspace.expanduser().resolve()
    if flow.workspace_root is not None and flow.workspace_root != workspace:
        raise ValueError("Flow was loaded for a different fixed workspace.")
    traversal_budget = _budget or _SubflowTraversalBudget()
    traversal_budget.consume(purpose="Validierung")
    cache = _cache if _cache is not None else {}
    planned_static_outputs = (
        _planned_static_outputs
        if _planned_static_outputs is not None
        else {}
    )
    flow_key = _filesystem_path_key(flow.source)
    if flow_key in _stack:
        raise ValueError("Cyclic subflow invocation detected.")
    if len(_stack) >= MAX_SUBFLOW_DEPTH:
        raise ValueError(
            f"Maximum subflow depth of {MAX_SUBFLOW_DEPTH} exceeded."
        )
    stack = (*_stack, flow_key)
    cache.setdefault(flow_key, flow)
    all_reserved_inputs = _all_reserved_inputs
    if all_reserved_inputs is None:
        all_reserved_inputs = _collect_reserved_flow_input_paths(
            flow,
            workspace=workspace,
            cache=cache,
            budget=traversal_budget,
        )
    flow_dir = flow.source.parent
    effective_flow_excluded_paths = tuple(
        dict.fromkeys((*_inherited_excluded_paths, *flow.excluded_paths))
    )
    _set_flow_diagnostic(
        phase="validate-flow-exclusions", flow=flow.source,
    )
    resolve_excluded_paths(workspace, effective_flow_excluded_paths)
    produced: set[str] = set()

    for step in flow.steps:
        _set_flow_diagnostic(
            phase="validate-step", flow=flow.source,
            step=step.step_id,
        )
        if step.flow is not None:
            child = _load_subflow_definition(
                step,
                workspace=workspace,
                cache=cache,
            )
            _validate_subflow_interface(step, child)
            validate_flow(
                child,
                workspace=workspace,
                config_loader=config_loader,
                admin_config_loader=admin_config_loader,
                _cache=cache,
                _stack=stack,
                _inherited_excluded_paths=effective_flow_excluded_paths,
                _budget=traversal_budget,
                _planned_static_outputs=planned_static_outputs,
                _all_reserved_inputs=all_reserved_inputs,
                _compact_ancestor=_compact_ancestor or not flow.retain_intermediate,
                delete_invalid_checkpoints=delete_invalid_checkpoints,
            )
            _set_flow_diagnostic(
                phase="validate-step", flow=flow.source,
                step=step.step_id,
            )
            if step.foreach is not None:
                source_id = _foreach_output_source(step.foreach)
                if source_id is not None and source_id not in produced:
                    raise ValueError(
                        f"foreach source {source_id!r} is not before "
                        f"Step {step.step_id!r} available."
                    )
            produced.add(step.step_id)
            continue

        if step.json_operation is not None or step.filesystem_operation is not None or step.python_script is not None or step.skill_script is not None or step.skill_context_inventory is not None:
            if step.filesystem_operation is not None and step.filesystem_operation["kind"] == "inventory":
                if os.name not in {"posix", "nt"} or (os.name == "posix" and (not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"))):
                    raise ValueError("Secure directory inventory requires POSIX or Windows.")
                directory_template = step.filesystem_operation["directory"]
                if _INPUT_EXPR.search(directory_template) is None:
                    inventory_root = _workspace_directory(workspace, directory_template)
                    if step.output is not None and _INPUT_EXPR.search(step.output) is None:
                        static_inventory_output = _output_for_iteration(
                            step, workspace=workspace, item=None,
                        )
                        if (
                            static_inventory_output == inventory_root
                            or inventory_root in static_inventory_output.parents
                        ):
                            raise ValueError(
                                "Inventory output must not be inside the inventoried directory."
                            )
            if not (step.output is not None):
                raise AssertionError("Runtime invariant failed: step.output is not None")
            allowed_formats = {"json", "text"} if step.skill_script is not None else {"json"}
            if step.workspace_access != "none" or step.response_format not in allowed_formats:
                raise ValueError("Deterministic steps require workspace_access=none and a supported response format.")
            if step.foreach is not None and step.python_script is None and step.skill_script is None:
                raise ValueError("JSON operation does not support foreach.")
            if step.skill_script is not None or step.skill_context_inventory is not None:
                spec = step.skill_script or step.skill_context_inventory
                session = create_session(workspace, _resolve_config(step, flow_dir=flow_dir) if step.config is not None else None,
                                         spec["skill"], config_loader=config_loader, admin_loader=admin_config_loader)
                if step.skill_script is not None:
                    session.validate_script(spec)
                else:
                    session.inventory(spec, flow_fingerprint="validation")
            if step.foreach is None and _INPUT_EXPR.search(step.output) is None:
                static_output = _output_for_iteration(
                    step, workspace=workspace, item=None,
                )
                if not (static_output is not None):
                    raise AssertionError("Runtime invariant failed: static_output is not None")
                key = _filesystem_path_key(static_output)
                if key in all_reserved_inputs:
                    raise ValueError("JSON output conflicts with reserved input.")
                # A conditional writer might be skipped; only reserve its
                # output after the when condition has been evaluated.
                if step.when is None:
                    _prepare_flow_output(
                        step, workspace=workspace, output=static_output,
                        delete_invalid_checkpoints=delete_invalid_checkpoints,
                        defer_existing_output=(
                            _compact_ancestor or not flow.retain_intermediate
                        ),
                    )
                    previous = planned_static_outputs.get(key)
                    if previous is not None and not step.overwrite_output:
                        raise ValueError("JSON output conflicts with planned output.")
                    planned_static_outputs[key] = f"{flow.source.name}:{step.step_id}"
            produced.add(step.step_id)
            continue

        if not (step.prompt_file is not None):
            raise AssertionError("Runtime invariant failed: step.prompt_file is not None")
        prompt_path = _flow_resource_path(
            step.flow_root or workspace,
            step.prompt_file,
            purpose=f"Prompt file for step {step.step_id!r}",
            must_exist=True,
        )
        prompt = prepare_prompt_file(step.flow_root or workspace, prompt_path)
        template = PromptTemplate.parse(prompt.content)
        known_templates = [template]
        required_templates = (
            []
            if (
                isinstance(step.conversation_items, tuple)
                and not step.conversation_items
                and step.conversation_final_prompt_file is not None
            )
            else [template]
        )
        if step.conversation_final_prompt_file is not None:
            final_prompt_path = _flow_resource_path(
                step.flow_root or workspace,
                step.conversation_final_prompt_file,
                purpose=(
                    f"Finale Conversation-Prompt file for step "
                    f"{step.step_id!r}"
                ),
                must_exist=True,
            )
            final_prompt = prepare_prompt_file(step.flow_root or workspace, final_prompt_path)
            final_template = PromptTemplate.parse(final_prompt.content)
            known_templates.append(final_template)
            required_templates.append(final_template)
            for name in final_template.variables:
                raw = step.variables.get(name, step.global_variables.get(name))
                if raw is not None and _CONVERSATION_ITEM_EXPR.search(raw):
                    raise ValueError(
                        f"Final conversation prompt for step "
                        f"{step.step_id!r} cannot use variable {name!r} with "
                        "${conversation.item...}."
                    )

        supplied = set(step.variables)
        available = supplied | set(step.global_variables) | set(step.json_inputs or {})
        known = {
            name
            for current_template in known_templates
            for name in current_template.variables
        }
        required = {
            name
            for current_template in required_templates
            for name in current_template.variables
        }
        unknown = sorted(supplied - known)
        missing = sorted(required - available)
        if unknown:
            raise ValueError(
                f"Step {step.step_id!r} setzt unknowne "
                "Prompt-Variable(n): "
                + ", ".join(unknown)
            )
        if missing:
            raise ValueError(
                f"Step {step.step_id!r} does not set all "
                "prompt variables: "
                + ", ".join(missing)
            )

        context_paths = _contexts_for_step(
            step,
            workspace=workspace,
        )
        prepare_file_options(
            workspace,
            context_files=context_paths,
            prompt_file=None,
            output=None,
            overwrite_output=False,
        )

        config = _resolve_config(
            step,
            flow_dir=flow_dir,
        ).expanduser()
        config_argument: Path | None = None
        if step.config is not None:
            if not config.exists():
                raise ValueError(
                    f"Configuration for step {step.step_id!r} "
                    f"does not exist: {config}"
                )
            if not config.is_file():
                raise ValueError(
                    f"Configuration for step {step.step_id!r} "
                    f"is not a file: {config}"
                )
            config_argument = config
        try:
            config = config_loader(config_argument)
        except Exception as exc:
            raise ValueError(
                f"Configuration for step {step.step_id!r} "
                f"is invalid: {exc}"
            ) from exc

        if step.skill_resources:
            # Match the effective user/project skill selection used at execution.
            from cli_agent.settings.project_config import read_project_overrides
            effective = (load_config(config_argument, workspace=workspace)
                         if read_project_overrides(workspace) else config)
            settings = effective.skills
            manager = SkillManager(settings.paths if settings.enabled else (), workspace,
                                   disabled=settings.disabled, selected=step.skills)
            manager.initialize(step.skills, resources=step.skill_resources)

        if step.with_mcp:
            # MCP selection is static: reject invalid admin/identity/access
            # combinations before any previous step can invoke tools or write.
            try:
                apply_named_mcp_overrides(
                    config,
                    admin_config=admin_config_loader(),
                    server_names=step.with_mcp,
                    workspace_access=step.workspace_access,
                    workspace=workspace,
                )
            except (ValueError, PermissionError) as exc:
                raise type(exc)(
                    f"MCP selection for step {step.step_id!r} "
                    f"is invalid: {exc}"
                ) from exc

        if (
            step.foreach is None
            and step.output is not None
            and _INPUT_EXPR.search(step.output) is None
        ):
            static_output = _output_for_iteration(
                step,
                workspace=workspace,
                item=None,
            )
            if not (static_output is not None):
                raise AssertionError("Runtime invariant failed: static_output is not None")
            static_output_key = _filesystem_path_key(static_output)
            reserved_input = all_reserved_inputs.get(static_output_key)
            if reserved_input is not None:
                raise ValueError(
                    f"Output file for step {step.step_id!r} conflicts "
                    "with a reserved flow input: "
                    f"{reserved_input}"
                )
            if step.when is None:
                from cli_agent.settings.project_config import read_project_overrides
                label_config = (load_config(config_argument, workspace=workspace)
                                if read_project_overrides(workspace) else config)
                label_mode = effective_mode(getattr(label_config, "output_ai_label", "none"),
                                            getattr(admin_config_loader(), "minimum_output_ai_label", "none"), step.ai_label)
                _check_ai_companion(step, workspace=workspace, output=static_output,
                                    reserved_inputs=all_reserved_inputs, mode=label_mode,
                                    defer_existing_output=_compact_ancestor or not flow.retain_intermediate)
                _prepare_flow_output(
                    step,
                    workspace=workspace,
                    output=static_output,
                    delete_invalid_checkpoints=delete_invalid_checkpoints,
                    defer_existing_output=(
                        _compact_ancestor or not flow.retain_intermediate
                    ),
                )
                previous_writer = planned_static_outputs.get(static_output_key)
                if previous_writer is not None and not step.overwrite_output:
                    raise ValueError(
                        f"Output file for step {step.step_id!r} conflicts "
                        f"with the planned output of step {previous_writer!r}; "
                        "the later step does not permit overwriting."
                    )
                planned_static_outputs[static_output_key] = (
                    f"{flow.source.name}:{step.step_id}"
                )

        if step.foreach is not None:
            source_id = _foreach_output_source(step.foreach)
            if source_id is not None and source_id not in produced:
                raise ValueError(
                    f"foreach source {source_id!r} is not before "
                    f"Step {step.step_id!r} available."
                )

        if isinstance(step.conversation_items, str):
            source_match = _FOREACH.fullmatch(step.conversation_items)
            if source_match is not None:
                source_id = source_match.group(1)
                if source_id not in produced:
                    raise ValueError(
                        f"conversation_items-Source {source_id!r} is not before "
                        f"Step {step.step_id!r} available."
                    )

        produced.add(step.step_id)

def _preflight_concrete_invocation_outputs(
    flow: FlowDefinition,
    *,
    workspace: Path,
    cache: dict[str, FlowDefinition],
    flow_input: dict[str, Any],
    reserved_inputs: dict[str, Path],
    claimed_outputs: dict[str, str],
    namespace: str,
    run_start_snapshots: dict[str, _RunStartSnapshot],
    budget: _SubflowTraversalBudget,
    call_stack: tuple[str, ...] = (),
    compact_markers: dict[str, bytes] | None = None,
    config_loader: Callable[[Path | None], AppConfig] = load_config,
    admin_config_loader: Callable[[], AdminConfig] = load_admin_config,
) -> None:
    """Preflight outputs that are concrete before an invocation starts.

    This is also used for runtime-selected child invocations whose ancestors
    were speculative at startup. Static outputs are always checked. Foreach outputs are additionally
    checked when their source can be reconstructed from the immutable
    overall run-start snapshot for this concrete invocation. Descendants
    whose source is first produced during the current run remain deferred
    until that source becomes available.
    """

    budget.consume(purpose="Preflight")
    flow_key = _filesystem_path_key(flow.source)
    if flow_key in call_stack:
        raise ValueError("Cyclic subflow invocation detected.")
    if len(call_stack) >= MAX_SUBFLOW_DEPTH:
        raise ValueError(
            f"Maximum subflow depth of {MAX_SUBFLOW_DEPTH} exceeded."
        )
    if not flow.retain_intermediate and compact_markers is not None:
        result = compact_checkpoints.read_checkpoint(
            workspace, flow.source, namespace, flow_input, compact_markers,
            lambda path: _workspace_path(
                workspace, path, purpose="Preserved compact output", must_exist=True,
            ),
            flow_root=flow.flow_root, root_identity=invocation.current_identity.get(),
        )
        if result is not None:
            _claim_compact_preserved_outputs(
                result, claimed_outputs=claimed_outputs, namespace=namespace,
                reserved_inputs=reserved_inputs,
            )
            return
    next_stack = (*call_stack, flow_key)
    # Resolve all checkpoint inputs for this concrete invocation before
    # claiming outputs from any of its steps.
    _reserve_checkpoint_status_inputs(
        flow, workspace=workspace, flow_input=flow_input,
        reserved_inputs=reserved_inputs, claimed_outputs=claimed_outputs,
    )
    case_colliding_step_ids = _case_colliding_step_ids(
        flow,
        workspace=workspace,
    )
    snapshot = run_start_snapshots.get(namespace)
    available_outputs = (
        snapshot.available_outputs
        if snapshot is not None
        else {}
    )
    output_json = snapshot.output_json if snapshot is not None else {}

    known_statuses = {
        step.step_id: "completed" for step in flow.steps
        if step.step_id in available_outputs
    }
    for step in flow.steps:
        # An outputless, unconditional predecessor that reaches this point is
        # structurally completed. Its status must not remain unknown during
        # child preflight, orrwise skipped-status guards can claim outputs
        # belonging to later executable steps.
        condition = _evaluate_when(
            step.when, outputs=available_outputs, statuses=known_statuses,
            flow_input=flow_input, allow_unknown=True,
            output_json=output_json,
        )
        if condition is False:
            known_statuses[step.step_id] = "skipped"
            continue
        if condition is None:
            # This condition depends on an output produced later during the
            # invocation. Do not claim its output path (or descend into its
            # subflow) speculatively: anorr mutually exclusive branch may
            # target the same path. Runtime preflight still checks the
            # selected branch before that step executes.
            continue
        if step.foreach is None:
            if condition is True:
                known_statuses[step.step_id] = "completed"
        else:
            foreach_status = _known_foreach_execution_status(
                step, outputs=available_outputs, statuses=known_statuses,
                flow_input=flow_input, condition=condition,
                output_json=output_json,
            )
            if foreach_status is not None:
                known_statuses[step.step_id] = foreach_status
                if foreach_status == "skipped":
                    continue
        _set_flow_diagnostic(
            phase="preflight-subflow-batch", flow=flow.source,
            namespace=namespace, step=step.step_id,
        )
        if step.flow is not None:
            if step.foreach is None:
                items = [None]
                iteration_ids: list[str | None] = [None]
            else:
                source_id = _foreach_output_source(step.foreach)
                if source_id is not None and source_id not in available_outputs:
                    continue
                items = _foreach_items(
                    step,
                    outputs=available_outputs,
                    flow_input=flow_input,
                )
                iteration_ids = _iteration_ids(
                    step,
                    items=items,
                    flow_input=flow_input,
                )
            if _when_uses_item(step.when):
                eligible = [
                    (element, iid) for element, iid in zip(items, iteration_ids)
                    if _evaluate_when(
                        step.when, outputs=available_outputs, statuses=known_statuses,
                        flow_input=flow_input, item=element, iteration_id=iid,
                        allow_unknown=True,
                        output_json=output_json,
                    ) is not False
                ]
                items = [element for element, _ in eligible]
                iteration_ids = [iid for _, iid in eligible]
                if not items:
                    known_statuses[step.step_id] = "skipped"
                    continue

            if not _subflow_inputs_resolvable_at_run_start(
                step,
                available_outputs=available_outputs,
            ):
                continue

            child = _load_subflow_definition(
                step,
                workspace=workspace,
                cache=cache,
            )
            _validate_subflow_interface(step, child)
            for item, iteration_id in zip(items, iteration_ids):
                _set_flow_diagnostic(
                    phase="preflight-render-subflow-inputs",
                    flow=flow.source, namespace=namespace,
                    step=step.step_id, iteration_id=iteration_id,
                )
                child_input = _render_subflow_inputs(
                    step,
                    item=item,
                    iteration_id=iteration_id,
                    outputs=available_outputs,
                    output_json=output_json,
                    flow_input=flow_input,
                )
                child_namespace = _child_invocation_namespace(
                    namespace,
                    step,
                    iteration_id=iteration_id,
                    case_colliding_step_ids=case_colliding_step_ids,
                )
                _preflight_concrete_invocation_outputs(
                    child,
                    workspace=workspace,
                    cache=cache,
                    flow_input=child_input,
                    reserved_inputs=reserved_inputs,
                    claimed_outputs=claimed_outputs,
                    namespace=child_namespace,
                    run_start_snapshots=run_start_snapshots,
                    budget=budget,
                    call_stack=next_stack,
                    compact_markers=compact_markers,
                    config_loader=config_loader, admin_config_loader=admin_config_loader,
                )
            continue

        if step.output is None:
            continue

        if step.foreach is None:
            _set_flow_diagnostic(
                phase="preflight-resolve-output", flow=flow.source,
                namespace=namespace, step=step.step_id,
            )
            outputs_to_claim = [
                (
                    _output_for_iteration(
                        step,
                        workspace=workspace,
                        item=None,
                        flow_input=flow_input,
                    ),
                    None,
                )
            ]
        else:
            source_id = _foreach_output_source(step.foreach)
            if source_id is not None and source_id not in available_outputs:
                continue
            items = _foreach_items(
                step,
                outputs=available_outputs,
                flow_input=flow_input,
            )
            iteration_ids = _iteration_ids(
                step,
                items=items,
                flow_input=flow_input,
            )
            if _when_uses_item(step.when):
                eligible = [
                    (element, iid) for element, iid in zip(items, iteration_ids)
                    if _evaluate_when(
                        step.when, outputs=available_outputs, statuses=known_statuses,
                        flow_input=flow_input, item=element, iteration_id=iid,
                        allow_unknown=True,
                        output_json=output_json,
                    ) is not False
                ]
                items = [element for element, _ in eligible]
                iteration_ids = [iid for _, iid in eligible]
                if not items:
                    known_statuses[step.step_id] = "skipped"
                    continue
            outputs_to_claim = []
            for item, iteration_id in zip(items, iteration_ids):
                _set_flow_diagnostic(
                    phase="preflight-resolve-output", flow=flow.source,
                    namespace=namespace, step=step.step_id,
                    iteration_id=iteration_id,
                )
                output = _output_for_iteration(
                    step,
                    workspace=workspace,
                    item=item,
                    iteration_id=iteration_id,
                    flow_input=flow_input,
                )
                outputs_to_claim.append((output, iteration_id))
            seen_output_keys: set[str] = set()
            for output, iteration_id in outputs_to_claim:
                _set_flow_diagnostic(
                    phase="preflight-check-output-path", flow=flow.source,
                    namespace=namespace, step=step.step_id,
                    iteration_id=iteration_id, output=output,
                )
                if output is None:
                    continue
                key = _filesystem_path_key(output)
                if key in seen_output_keys:
                    raise ValueError(
                        f"Step {step.step_id!r} produces for multiple "
                        "foreach items nonunique output paths."
                    )
                seen_output_keys.add(key)

        label_mode = _effective_step_label(step, flow=flow, workspace=workspace,
                                           config_loader=config_loader, admin_config_loader=admin_config_loader)
        for output, iteration_id in outputs_to_claim:
            if not (output is not None):
                raise AssertionError("Runtime invariant failed: output is not None")
            _set_flow_diagnostic(
                phase="preflight-claim-output", flow=flow.source,
                namespace=namespace, step=step.step_id,
                iteration_id=iteration_id, output=output,
            )
            key = _filesystem_path_key(output)
            reserved_input = reserved_inputs.get(key)
            if reserved_input is not None:
                raise ValueError(
                    f"Output file for step {step.step_id!r} conflicts "
                    "with a reserved flow input: "
                    f"{reserved_input}"
                )
            _check_ai_companion(step, workspace=workspace, output=output, reserved_inputs=reserved_inputs, mode=label_mode)
            _check_concrete_output_target(step, workspace=workspace, output=output)
            _claim_output(
                claimed_outputs,
                path=output,
                owner=namespace + _output_owner(
                    step,
                    iteration_id=iteration_id,
                ),
                allow_replace=step.overwrite_output,
            )


def _effective_step_retry_policy(
    step: FlowStep, flow_retry_policy: ModelRetryPolicy | None,
) -> ModelRetryPolicy | None:
    """Apply only explicitly overridden retry fields, retaining inherited defaults."""
    if step.retry_overrides is None:
        return flow_retry_policy
    defaults = flow_retry_policy or ModelRetryPolicy()
    values = step.retry_overrides
    return ModelRetryPolicy(
        max_attempts=values.get("max_attempts", defaults.max_attempts),
        initial_delay_seconds=values.get(
            "initial_delay_seconds", defaults.initial_delay_seconds
        ),
        backoff_multiplier=values.get(
            "backoff_multiplier", defaults.backoff_multiplier
        ),
        max_delay_seconds=values.get(
            "max_delay_seconds", defaults.max_delay_seconds
        ),
    )


def _eligible_step_iterations(
    step: FlowStep,
    *,
    outputs: dict[str, str],
    statuses: dict[str, str],
    flow_input: dict[str, Any],
    output_json: dict[str, bool],
) -> tuple[list[Any], list[str | None]]:
    """Resolve step items and apply item-local conditions without side effects."""
    items = _foreach_items(step, outputs=outputs, flow_input=flow_input)
    iteration_ids = _iteration_ids(step, items=items, flow_input=flow_input)
    if _when_uses_item(step.when):
        selected = [
            (item, iteration_id)
            for item, iteration_id in zip(items, iteration_ids)
            if _evaluate_when(
                step.when, outputs=outputs, statuses=statuses,
                flow_input=flow_input, item=item,
                iteration_id=iteration_id, output_json=output_json,
            )
        ]
        items = [item for item, _ in selected]
        iteration_ids = [iteration_id for _, iteration_id in selected]
    return items, iteration_ids


def _reject_markdown_source_output_alias(
    step: FlowStep,
    *,
    workspace: Path,
    flow_input: dict[str, Any],
    output: Path | None,
) -> None:
    """A read-only section operation must never overwrite its source."""
    operation = step.filesystem_operation
    if (
        output is None
        or operation is None
        or operation["kind"] != "markdown_sections"
    ):
        return
    source = _workspace_path(
        workspace,
        Path(_render_input_text(operation["source_path"], flow_input)),
        purpose=f"Markdown-sourcedatei for step {step.step_id!r}",
        must_exist=False,
    )
    if _filesystem_path_key(source) == _filesystem_path_key(output):
        raise ValueError(
            "markdown_sections.output must not overwrite the Markdown source file "
            f"must not overwrite: {source}"
        )


@trace_flow_operation("filesystem")
def _execute_filesystem_step(
    step: FlowStep,
    *,
    workspace: Path,
    flow_input: dict[str, Any],
    output: Path | None,
    context: _FlowExecutionContext,
) -> str:
    """Execute an already prepared filesystem step and record its JSON checkpoint.

    Output ownership and checkpoint verification belong to the runner; this
    function owns only the selected filesystem operation and its result.
    """
    if not (step.filesystem_operation is not None):
        raise AssertionError("Runtime invariant failed: step.filesystem_operation is not None")
    if not (output is not None):
        raise AssertionError("Runtime invariant failed: output is not None")
    op = step.filesystem_operation
    if op["kind"] == "checkpoint_status":
        expected_source = _render_input_text(op["expected_source_path"], flow_input)
        result = {"completed": False, "checkpoint": None, "source_path": expected_source}
        if op.get("release_source_on_miss"):
            result["verification"] = None
        # Reject input/output aliasing before reading or writing any
        # candidate. Compare normalized workspace paths on both OSes.
        candidates = [
            _workspace_path(
                workspace, Path(_render_input_text(template, flow_input)),
                purpose="Checkpoint-Status", must_exist=False,
            )
            for template in op["paths"]
        ]
        source_path = _workspace_path(
            workspace, Path(expected_source),
            purpose="Checkpoint-sourcedatei", must_exist=False,
        )
        protected_inputs = [*candidates, source_path]
        if any(_filesystem_path_key(candidate) == _filesystem_path_key(output)
               for candidate in protected_inputs):
            raise ValueError(
                "checkpoint_status.output must not overwrite an input checkpoint "
                "nor overwrite the source file."
            )
        # A matching verification record is insufficient if
        # its source file has since been removed or replaced by
        # a directory. Never skip work for an orphaned checkpoint.
        source_exists = source_path.is_file()
        for candidate in candidates:
            if not source_exists or not candidate.is_file():
                continue
            try:
                raw_checkpoint = read_existing_output_text(
                    workspace, candidate, max_bytes=MAX_STRUCTURED_OUTPUT_BYTES,
                )
                payload = _parse_structured_output(raw_checkpoint, step_id=step.step_id)
            except (ValueError, OSError):
                continue
            if (isinstance(payload, dict)
                    and payload.get("status") == op["expected_status"]
                    and payload.get("source_path") == expected_source):
                result.update(completed=True, checkpoint=str(candidate.relative_to(workspace)))
                if op.get("release_source_on_miss"):
                    result["verification"] = payload
                break
        answer = _json_dumps_preserving_numbers(result)
        if len(answer.encode("utf-8")) > MAX_STRUCTURED_OUTPUT_BYTES:
            raise ValueError(
                "checkpoint_status exceeds the output size limit."
            )
        target = prepare_output_target(workspace, output, overwrite=True)
        target.write_text(answer)
        context.completed_json_outputs[_filesystem_path_key(output)] = _checkpoint_fingerprint(answer)
        if op.get("release_source_on_miss") and result["completed"]:
            # A completed read is no longer a future invocation,
            # but its verified source remains protected globally.
            # A miss never adds this guard, so the parent may write.
            if not (context.reserved_inputs is not None):
                raise AssertionError("Runtime invariant failed: context.reserved_inputs is not None")
            context.reserved_inputs[_filesystem_path_key(source_path)] = source_path
        return answer
    if op["kind"] == "assert_file":
        from cli_agent.security.filesystem_security import regular_file_has_multiple_links
        from pathlib import PureWindowsPath
        candidate = _render_input_text(op["path"], flow_input)
        raw = Path(candidate)
        win = PureWindowsPath(candidate)
        if (not candidate or raw.is_absolute() or win.is_absolute()
                or win.drive or ".." in raw.parts or ".." in win.parts):
            raise ValueError("assert_file requires a safe workspace-relative path.")
        target_path = _workspace_path(workspace, raw, purpose="assert_file target", must_exist=True)
        if _filesystem_path_key(target_path) == _filesystem_path_key(output):
            raise ValueError("assert_file.output must not overwrite the asserted file.")
        lexical = (workspace / raw).absolute()
        if os.path.normcase(str(lexical)) != os.path.normcase(str(target_path)):
            raise ValueError("assert_file forbids symlink or junction indirection.")
        if not target_path.is_file() or regular_file_has_multiple_links(target_path):
            raise ValueError(f"assert_file requires a regular, unique file: {candidate}")
        payload = {"status": "ok", "path": candidate, "size_bytes": target_path.stat().st_size}
        answer = _json_dumps_preserving_numbers(payload)
        prepare_output_target(workspace, output, overwrite=True).write_text(answer)
        context.completed_json_outputs[_filesystem_path_key(output)] = _checkpoint_fingerprint(answer)
        return answer
    if op["kind"] == "markdown_sections":
        _reject_markdown_source_output_alias(
            step, workspace=workspace, flow_input=flow_input, output=output,
        )
        source_path = _render_input_text(op["source_path"], flow_input)
        transformed = markdown_sections(
            workspace, source_path,
            target_chars=op.get("target_chars", 30000),
            max_sections=op.get("max_sections", 32),
            always_sections=op.get("always_sections", False),
        )
        answer = _json_dumps_preserving_numbers(transformed)
        target = prepare_output_target(workspace, output, overwrite=step.overwrite_output)
        target.write_text(answer)
        context.completed_json_outputs[_filesystem_path_key(output)] = _checkpoint_fingerprint(answer)
        return answer
    directory = _render_input_text(op["directory"], flow_input)
    inventory_root = _workspace_directory(workspace, directory)
    if output == inventory_root or inventory_root in output.parents:
        raise ValueError("Inventory output must not be inside the inventoried directory.")
    transformed = inventory_directory(
        workspace, directory,
        recursive=op.get("recursive", False),
        extensions=tuple(op.get("extensions", [])),
        exclude_names=tuple(op.get("exclude_names", [])),
        max_entries=op.get("max_entries", MAX_INVENTORY_ENTRIES),
        stable_slugs=op.get("stable_slugs", False),
    )
    answer = _json_dumps_preserving_numbers(transformed)
    if len(answer.encode("utf-8")) > MAX_STRUCTURED_OUTPUT_BYTES:
        raise ValueError("Inventory exceeds the output size limit.")
    target = prepare_output_target(
        workspace, output, overwrite=step.overwrite_output,
    )
    target.write_text(answer)
    context.completed_json_outputs[_filesystem_path_key(output)] = _checkpoint_fingerprint(answer)
    return answer


@trace_flow_operation("skill")
async def _execute_native_skill_step(
    step: FlowStep, *, flow: FlowDefinition, workspace: Path, flow_input: dict[str, Any],
    item: Any, iteration_id: str | None, output: Path | None,
    context: _FlowExecutionContext, outputs: dict[str, str],
) -> str:
    if not (output is not None and context.skill_sessions is not None):
        raise AssertionError("Runtime invariant failed: output is not None and context.skill_sessions is not None")
    spec = step.skill_script or step.skill_context_inventory
    if not (spec is not None):
        raise AssertionError("Runtime invariant failed: spec is not None")
    config_path = _resolve_config(step, flow_dir=flow.source.parent) if step.config is not None else None
    key = (str(config_path), spec["skill"])
    session = context.skill_sessions.get(key)
    if session is None:
        session = create_session(workspace, config_path, spec["skill"],
                                 config_loader=context.dependencies.load_config,
                                 admin_loader=context.dependencies.load_admin_config)
        context.skill_sessions[key] = session
    if step.skill_context_inventory is not None:
        # Include the static script declarations and inputs from this flow
        # so a changed analysis contract creates new addressed checkpoints.
        contract = [s.skill_script for s in flow.steps if s.skill_script is not None]
        flow_fingerprint = hashlib.sha256(json.dumps(contract, sort_keys=True).encode("utf-8")).hexdigest()
        answer = _json_dumps_preserving_numbers(session.inventory(spec, flow_fingerprint=flow_fingerprint))
    else:
        def render(template):
            return _render_dynamic_text(template, item=item, iteration_id=iteration_id,
                                        conversation_item=None, previous_output=None,
                                        outputs=outputs, flow_input=flow_input)
        json_values = _resolve_json_inputs(
            step, workspace=workspace, flow_input=flow_input, item=item,
            iteration_id=iteration_id, completed_json_outputs=context.completed_json_outputs,
        )
        inputs = []
        for entry in spec.get("inputs", []):
            if "json_input" in entry:
                inputs.append({"name": entry["name"], "text": json_values[entry["json_input"]]})
            else:
                source = next(k for k in entry if k != "name")
                inputs.append({"name": entry["name"], source: render(entry[source])})
        answer = await session.execute(spec, workspace=workspace,
                                       args=[render(arg) for arg in spec.get("args", [])],
                                       inputs=inputs, approval_callback=build_preapproval_callback(
                                           step.approve_tools, fallback=context.approval_callback))
    if step.response_format == "json":
        answer = _json_dumps_preserving_numbers(_parse_structured_output(answer, step_id=step.step_id))
    if step.output_schema is not None:
        from cli_agent.models.json_contract import json_contract_error
        error = json_contract_error(answer, step.output_schema)
        if error is not None:
            raise ValueError(f"Skill step {step.step_id!r} failed output_schema: {error}")
    prepare_output_target(workspace, output, overwrite=step.overwrite_output).write_text(answer)
    if step.response_format == "json":
        if not (context.completed_json_outputs is not None):
            raise AssertionError("Runtime invariant failed: context.completed_json_outputs is not None")
        context.completed_json_outputs[_filesystem_path_key(output)] = _checkpoint_fingerprint(answer)
    return answer


@trace_flow_operation("python")
async def _execute_python_step(
    step: FlowStep, *, workspace: Path, flow_input: dict[str, Any],
    item: Any, iteration_id: str | None, output: Path | None,
    context: _FlowExecutionContext,
) -> str:
    if not (step.python_script is not None and output is not None):
        raise AssertionError("Runtime invariant failed: step.python_script is not None and output is not None")
    if not (context.completed_json_outputs is not None):
        raise AssertionError("Runtime invariant failed: context.completed_json_outputs is not None")
    json_values = _resolve_json_inputs(
        step, workspace=workspace, flow_input=flow_input, item=item,
        iteration_id=iteration_id,
        completed_json_outputs=context.completed_json_outputs,
    )
    envelope = {
        "inputs": {key: _parse_structured_output(value, step_id=step.step_id)
                   for key, value in json_values.items()},
        "flow_input": flow_input, "item": item,
        "iteration_id": iteration_id,
    }
    answer = await run_script(
        workspace=workspace, config=step.python_script,
        envelope_json=_json_dumps_preserving_numbers(envelope),
    )
    # Normalize JSON to a compact, lossless representation before writing.
    # OutputTarget writes text with platform-native newlines on Windows;
    # hashing subprocess stdout directly can otherwise disagree with the
    # persisted checkpoint and reject untouched json_inputs during foreach.
    answer = _json_dumps_preserving_numbers(
        _parse_structured_output(answer, step_id=step.step_id)
    )
    if step.output_schema is not None:
        from cli_agent.models.json_contract import json_contract_error
        error = json_contract_error(answer, step.output_schema)
        if error is not None:
            raise ValueError(f"Python step {step.step_id!r} failed output_schema: {error}")
    prepare_output_target(workspace, output, overwrite=step.overwrite_output).write_text(answer)
    context.completed_json_outputs[_filesystem_path_key(output)] = _checkpoint_fingerprint(answer)
    return answer

@trace_flow_operation("json")
def _execute_json_step(
    step: FlowStep,
    *,
    outputs: dict[str, str],
    workspace: Path,
    flow: FlowDefinition,
    namespace: str,
    flow_input: dict[str, Any],
    item: Any,
    iteration_id: str | None,
    output: Path | None,
    context: _FlowExecutionContext,
) -> str:
    """Resolve, transform and persist JSON data after output preflight."""
    if not (step.json_operation is not None):
        raise AssertionError("Runtime invariant failed: step.json_operation is not None")
    if not (output is not None):
        raise AssertionError("Runtime invariant failed: output is not None")
    if not (context.completed_json_outputs is not None):
        raise AssertionError("Runtime invariant failed: context.completed_json_outputs is not None")
    _set_flow_diagnostic(
        phase="json-operation", flow=flow.source,
        namespace=namespace, step=step.step_id, output=output,
    )
    json_values = _resolve_json_inputs(
        step,
        workspace=workspace,
        flow_input=flow_input,
        item=item,
        iteration_id=iteration_id,
        completed_json_outputs=context.completed_json_outputs,
    )
    operation = step.json_operation
    source = _parse_structured_output(
        json_values[operation["input"]], step_id=step.step_id,
    )
    if operation["kind"] == "json_project":
        transformed = project_fields(source, fields=operation["fields"])
    elif operation["kind"] == "json_validate_allowed_values":
        transformed = validate_allowed_values(
            allowed=_parse_structured_output(json_values["allowed"], step_id=step.step_id),
            candidate=source,
            allowed_path=operation["allowed_path"],
            values_path=operation["values_path"],
            null_policy=operation.get("null_policy", "forbid"),
            on_invalid=operation.get("on_invalid", "report"),
        )
    elif operation["kind"] == "json_join_aliases":
        transformed = join_by_alias(
            items=source,
            mapping=_parse_structured_output(json_values["mapping"], step_id=step.step_id),
            items_path=operation["items_path"],
            item_id_path=operation["item_id_path"],
            item_key_path=operation["item_key_path"],
            mapping_path=operation["mapping_path"],
            mapping_id_path=operation["mapping_id_path"],
            mapping_alias_path=operation["mapping_alias_path"],
            id_prefix=_render_input_text(operation.get("id_prefix", ""), flow_input),
            require_all_aliases=operation.get("require_all_aliases", True),
            source_field=operation.get("source_field", "item_id"),
            target_field=operation.get("target_field", "topic_id"),
            output_field=operation.get("output_field", "assignments"),
            wrap_batches=operation.get("wrap_batches", True),
        )
    elif operation["kind"] == "json_validate_partition":
        transformed = validate_partition(
            source=flow_input[operation["source_input"]], result=source,
            source_path=operation["source_path"],
            source_records_path=operation.get("source_records_path"),
            reference_template=operation["reference_template"],
            distinct_path=operation["distinct_path"],
            min_distinct=operation["min_distinct"],
            selected_path=operation["selected_path"],
            references_path=operation["references_path"],
            excluded_path=operation["excluded_path"],
            source_members_path=operation["source_members_path"],
            result_members_path=operation["result_members_path"],
            source_status_path=operation.get("source_status_path", "/status"),
            source_warnings_path=operation.get("source_warnings_path", "/warnings"),
            result_status_path=operation.get("result_status_path", "/status"),
            result_warnings_path=operation.get("result_warnings_path", "/warnings"),
            result_id_path=operation.get("result_id_path"),
            result_id_prefix=operation.get("result_id_prefix", ""),
            member_fields=operation["member_fields"],
            result_id_pattern=operation.get("result_id_pattern"),
            member_patterns=operation.get("member_patterns"),
            result_path_field=operation.get("result_path_field"),
            result_path_template=operation.get("result_path_template"),
        )
    elif operation["kind"] == "doctrine_taxonomy_profile":
        transformed = build_doctrine_taxonomy_profile(source)
    elif operation["kind"] == "prepare_doctrine_consolidation":
        transformed = prepare_doctrine_consolidation_batches(
            outline=source,
            taxonomy=_parse_structured_output(json_values["taxonomy"], step_id=step.step_id),
            batch_size=operation.get("batch_size", 12),
        )
    elif operation["kind"] == "assemble_doctrine_consolidation":
        transformed = assemble_doctrine_consolidation(
            outline=source,
            taxonomy=_parse_structured_output(json_values["taxonomy"], step_id=step.step_id),
            batches=_parse_structured_output(outputs[operation["batches_step"]], step_id=step.step_id),
            results=_parse_structured_output(outputs[operation["results_step"]], step_id=step.step_id),
        )
    elif operation["kind"] == "prepare_outline_tasks":
        transformed = prepare_section_outline_tasks(
            sections=source,
            analyses=_parse_structured_output(outputs[operation["results_step"]], step_id=step.step_id),
        )
    elif operation["kind"] == "assemble_section_outlines":
        transformed = assemble_section_outlines(
            tasks=_parse_structured_output(outputs[operation["batches_step"]], step_id=step.step_id),
            results=_parse_structured_output(outputs[operation["results_step"]], step_id=step.step_id),
            source_path=_render_input_text(operation["expected_source_path"], flow_input),
            source_slug=_render_input_text(operation["expected_source_slug"], flow_input),
        )
    elif operation["kind"] == "prepare_doctrine_batches":
        transformed = prepare_doctrine_concept_batches(
            structure=source,
            analyses=_parse_structured_output(outputs[operation["results_step"]], step_id=step.step_id),
            batch_size=operation.get("batch_size", 3),
        )
    elif operation["kind"] == "assemble_doctrine_plan":
        transformed = assemble_doctrine_concept_plan(
            structure=source,
            results=_parse_structured_output(outputs[operation["results_step"]], step_id=step.step_id),
            batches=_parse_structured_output(outputs[operation["batches_step"]], step_id=step.step_id),
        )
    elif operation["kind"] == "group_items":
        routes = _parse_structured_output(json_values["routes"], step_id=step.step_id)
        topics = _parse_structured_output(json_values["topics"], step_id=step.step_id)
        if operation.get("canonicalize_route_ids", False):
            routes = canonicalize_group_routes(
                routes=routes,
                sections=_parse_structured_output(json_values["sections"], step_id=step.step_id),
                topics=topics,
            )
        transformed = group_assigned_items(
            routes=routes,
            assignments=_parse_structured_output(json_values["assignments"], step_id=step.step_id),
            topic_plan=topics,
            max_concept_bytes=operation.get("max_concept_bytes", 80000),
            serializer=_json_dumps_preserving_numbers,
        )
    elif operation["kind"] == "verify_coverage":
        transformed = verify_assigned_coverage(
            plan=_parse_structured_output(json_values["plan"], step_id=step.step_id),
            results=_parse_structured_output(json_values["results"], step_id=step.step_id),
        )
    elif operation["kind"] == "build_okf_manifest":
        transformed = build_okf_manifest(
            plan=source,
            navigation=_parse_structured_output(json_values["navigation"], step_id=step.step_id),
            expected_source_path=_render_input_text(operation["expected_source_path"], flow_input),
        )
    elif operation["kind"] == "validate_okf_plan":
        transformed = validate_okf_plan(
            source, plan_kind=operation["plan_kind"],
            expected_source_path=(
                _render_input_text(operation["expected_source_path"], flow_input)
                if operation["plan_kind"] == "doctrine" else None
            ),
            expected_source_slug=(
                _render_input_text(operation["expected_source_slug"], flow_input)
                if operation["plan_kind"] == "doctrine" else None
            ),
            manifests=(
                _parse_structured_output(json_values["manifests"], step_id=step.step_id)
                if operation["plan_kind"] == "themes" else None
            ),
        )
    else:
        transformed = transform_json(
            kind=operation["kind"],
            value=source,
            batch_size=operation.get("batch_size", 5),
            max_batch_bytes=operation.get("max_batch_bytes", 80000),
            target_fragment_bytes=operation.get("target_fragment_bytes"),
            array_paths=operation.get("array_paths"),
            max_fragment_items=operation.get("max_fragment_items"),
            serializer=_json_dumps_preserving_numbers,
        )
    answer = _json_dumps_preserving_numbers(transformed)
    if len(answer.encode("utf-8")) > MAX_STRUCTURED_OUTPUT_BYTES:
        raise ValueError("JSON operation exceeds the output size limit.")
    target = prepare_output_target(
        workspace, output, overwrite=step.overwrite_output,
    )
    target.write_text(answer)
    context.completed_json_outputs[_filesystem_path_key(output)] = (
        _checkpoint_fingerprint(answer)
    )
    return answer


async def _validate_model_answer(
    step: FlowStep, *, workspace: Path, answer: str,
    flow_input: dict[str, Any], item: Any, iteration_id: str | None,
    json_input_values: dict[str, str],
) -> str | None:
    if not (step.output_validator is not None):
        raise AssertionError("Runtime invariant failed: step.output_validator is not None")
    value = _parse_structured_output(answer, step_id=step.step_id)
    if step.output_schema is not None:
        from cli_agent.models.json_contract import json_contract_error
        error = json_contract_error(answer, step.output_schema)
        if error is not None:
            return error
    envelope = {
        "output": value,
        "inputs": {key: _parse_structured_output(text, step_id=step.step_id)
                   for key, text in json_input_values.items()},
        "flow_input": flow_input,
        "item": item,
        "iteration_id": iteration_id,
        "step_id": step.step_id,
    }
    return await validate_answer(
        workspace=workspace, config=step.output_validator,
        envelope_json=_json_dumps_preserving_numbers(envelope),
    )


async def _validate_model_checkpoint(
    step: FlowStep, *, workspace: Path, output: Path, checkpoint: str,
    context: _FlowExecutionContext, flow_input: dict[str, Any],
    item: Any, iteration_id: str | None,
) -> str | None:
    if not (context.completed_json_outputs is not None):
        raise AssertionError("Runtime invariant failed: context.completed_json_outputs is not None")
    json_inputs = _resolve_json_inputs(
        step, workspace=workspace, flow_input=flow_input, item=item,
        iteration_id=iteration_id,
        completed_json_outputs=context.completed_json_outputs,
    )
    error = await _validate_model_answer(
        step, workspace=workspace, answer=checkpoint,
        flow_input=flow_input, item=item, iteration_id=iteration_id,
        json_input_values=json_inputs,
    )
    fingerprint = _checkpoint_fingerprint(checkpoint)
    if _checkpoint_fingerprint(read_existing_output_text(
        workspace, output, max_bytes=MAX_STRUCTURED_OUTPUT_BYTES,
    )) != fingerprint:
        raise ValueError(f"JSON checkpoint changed during output validation: {output}")
    if error is None:
        return checkpoint
    diagnostic = (
        f"Output validator rejected checkpoint for step {step.step_id!r}, "
        f"iteration {iteration_id!r} ({output}): {error}"
    )
    if not context.delete_invalid_checkpoints:
        raise ValueError(diagnostic)
    _flow_logger.warning("%s", sanitize_terminal_text(diagnostic, multiline=False))
    _delete_invalid_checkpoint(
        step, workspace=workspace, output=output,
        expected_fingerprint=fingerprint, reason="validator",
    )
    return None


@trace_flow_step("model")
async def _execute_model_iteration(
    step: FlowStep,
    *,
    flow: FlowDefinition,
    workspace: Path,
    context: _FlowExecutionContext,
    namespace: str,
    index: int,
    item: Any,
    iteration_id: str | None,
    output: Path | None,
    previous_output: str | None,
    outputs: dict[str, str],
    flow_input: dict[str, Any],
    effective_flow_excluded_paths: tuple[Path, ...],
    effective_retry_policy: ModelRetryPolicy | None,
    reserved_inputs: dict[str, Path],
    initial_checkpoint_paths: tuple[Path, ...],
    case_colliding_step_ids: frozenset[str],
    system_prompt_layers: tuple[tuple[str, str], ...] = (),
) -> str:
    """Run one prepared model/conversation iteration with current security guards.

    Checkpoint detection, output claims and previous-output snapshots are owned
    by the caller. The mutation protection set is calculated for each invocation
    so descendant reservations cannot become stale.
    """
    flow_dir = flow.source.parent
    contexts = _contexts_for_step(
        step,
        workspace=workspace,
    )
    config_file = (
        _resolve_config(
            step,
            flow_dir=flow_dir,
        )
        if step.config is not None
        else None
    )
    tool_allowlist = None
    scoped_write_files = None
    scoped_mkdir_dirs = None
    if step.tool_policy is not None:
        tool_allowlist = tuple(step.tool_policy["allowed_tools"])

        def scoped_path(template: str) -> Path:
            rendered = _render_dynamic_text(
                template, item=item, iteration_id=iteration_id,
                conversation_item=None, previous_output=None,
                outputs=outputs, flow_input=flow_input,
            )
            try:
                validate_portable_relative_path(rendered)
            except ValueError as exc:
                raise ValueError("tool_policy requires safe workspace-relative paths.") from exc
            path = Path(rendered)
            # Never canonicalize a symlinked ancestor into a new grant:
            # doing so could redirect write permission to another concept.
            current = workspace
            for component in path.parts:
                current = current / component
                if path_entry_is_symlink_or_reparse(current):
                    raise ValueError("tool_policy paths must not contain symlinks or junctions.")
            target = _workspace_path(workspace, path, purpose="Flow tool-policy path", must_exist=False)
            if (workspace / path).parts != target.parts:
                raise ValueError("tool_policy paths must use their exact canonical spelling.")
            return target

        if step.workspace_access == "write":
            scoped_write_files = tuple(
                scoped_path(x) for x in step.tool_policy.get("write_paths", ())
            )
            scoped_mkdir_dirs = (
                tuple(scoped_path(x) for x in step.tool_policy["mkdir_paths"])
                if "mkdir_paths" in step.tool_policy
                else tuple(dict.fromkeys(path.parent for path in scoped_write_files))
            )
    callback = build_preapproval_callback(
        step.approve_tools,
        fallback=context.approval_callback,
    )
    excluded_paths = (
        tuple(
            dict.fromkeys(
                (
                    *effective_flow_excluded_paths,
                    *step.excluded_paths,
                )
            )
        )
        if step.workspace_access in {"read", "write"}
        else ()
    )
    local_trace_step = _trace_step_for_iteration(
        step,
        index=index,
        case_colliding_step_ids=case_colliding_step_ids,
        iteration_id=(
            iteration_id
            if step.iteration_id is not None
            else None
        ),
    )
    trace_step = (
        namespace.replace("/", ".") + local_trace_step
        if namespace
        else local_trace_step
    )

    _set_flow_diagnostic(
        phase="model-or-mcp-execution", flow=flow.source,
        namespace=namespace, step=step.step_id,
        iteration_id=iteration_id, output=output,
    )
    # Child invocations may have resolved new protected inputs since
    # this parent invocation began. Do not cache the protection tuple.
    mutation_protected_paths = tuple(dict.fromkeys(
        path for path in (
            *reserved_inputs.values(),
            *context.run_start_checkpoint_paths,
            *initial_checkpoint_paths,
        ) if path.is_relative_to(workspace)
    ))
    if not (context.completed_json_outputs is not None):
        raise AssertionError("Runtime invariant failed: context.completed_json_outputs is not None")
    json_input_values = _resolve_json_inputs(
        step,
        workspace=workspace,
        flow_input=flow_input,
        item=item,
        iteration_id=iteration_id,
        completed_json_outputs=context.completed_json_outputs,
    )
    validator_options = {}
    if step.output_validator is not None:
        if output is not None:
            mutation_protected_paths = tuple(dict.fromkeys((*mutation_protected_paths, output)))

        async def answer_validator(answer: str) -> str | None:
            return await _validate_model_answer(
                step, workspace=workspace, answer=answer,
                flow_input=flow_input, item=item, iteration_id=iteration_id,
                json_input_values=json_input_values,
            )

        validator_options = {
            "answer_validator": answer_validator,
            "validation_retries": step.output_validator["retries"],
        }
    conversation_prompts = _conversation_prompts_for_iteration(
        step,
        workspace=workspace,
        outputs=outputs,
        item=item,
        iteration_id=iteration_id,
        previous_output=previous_output,
        flow_input=flow_input,
        json_input_values=json_input_values,
    )
    # Fresh agent/model context on each optional JSON-format restart. Do
    # not re-run HTTP retries or non-format failures as whole tasks.
    for json_attempt in range(step.json_restart_attempts + 1):
        try:
            if conversation_prompts is None:
                prompt = _prompt_for_iteration(
                    step,
                    workspace=workspace,
                    item=item,
                    iteration_id=iteration_id,
                    previous_output=previous_output,
                    outputs=outputs,
                    flow_input=flow_input,
                    json_input_values=json_input_values,
                )
                result = await run_once(
                    OneShotRunOptions(
                        workspace=workspace,
                        prompt=prompt,
                        config_file=config_file,
                        model=step.model,
                        workspace_access=step.workspace_access,
                        tool_allowlist=tool_allowlist,
                        scoped_write_files=scoped_write_files,
                        scoped_mkdir_dirs=scoped_mkdir_dirs,
                        with_data=step.with_data,
                        with_mcp=step.with_mcp,
                        retry_policy=effective_retry_policy,
                        response_format=step.response_format,
                        output_schema=step.output_schema,
                        context_files=contexts,
                        add_web_context=step.add_web_context,
                        output=output,
                        overwrite_output=step.overwrite_output,
                        ai_label=step.ai_label,
                        ai_label_position=step.ai_label_position,
                        approval_callback=callback,
                        user_message_callback=context.user_message_callback,
                        mutation_protected_paths=mutation_protected_paths,
                        excluded_paths=excluded_paths,
                        trace_step=trace_step,
                        system_prompt_layers=system_prompt_layers,
                        initial_skills=step.skills,
                        skill_resources=step.skill_resources,
                        automatic_skills=False,
                        **validator_options,
                    ),
                    dependencies=context.dependencies,
                )
            else:
                result = await run_conversation(
                    ConversationRunOptions(
                        workspace=workspace,
                        prompts=conversation_prompts,
                        config_file=config_file,
                        model=step.model,
                        workspace_access=step.workspace_access,
                        tool_allowlist=tool_allowlist,
                        scoped_write_files=scoped_write_files,
                        scoped_mkdir_dirs=scoped_mkdir_dirs,
                        with_data=step.with_data,
                        with_mcp=step.with_mcp,
                        retry_policy=effective_retry_policy,
                        response_format=step.response_format,
                        output_schema=step.output_schema,
                        context_files=contexts,
                        add_web_context=step.add_web_context,
                        output=output,
                        overwrite_output=step.overwrite_output,
                        ai_label=step.ai_label,
                        ai_label_position=step.ai_label_position,
                        approval_callback=callback,
                        user_message_callback=context.user_message_callback,
                        mutation_protected_paths=mutation_protected_paths,
                        excluded_paths=excluded_paths,
                        trace_step=trace_step,
                        system_prompt_layers=system_prompt_layers,
                        initial_skills=step.skills,
                        skill_resources=step.skill_resources,
                        automatic_skills=False,
                        **validator_options,
                    ),
                    dependencies=context.dependencies,
                )
            break
        except ValueError as exc:
            if (not str(exc).startswith("Das Modell hat auch nach ")
                    or "Korrekturversuchen kein valid JSON:" not in str(exc)
                    or json_attempt >= step.json_restart_attempts):
                raise
            _flow_logger.warning(
                "flow_json_restart step=%s iteration=%s next_attempt=%d",
                step.step_id, iteration_id, json_attempt + 2,
            )
    if output is not None and step.response_format == "json":
        _parse_structured_output(result.answer, step_id=step.step_id)
        # OutputTarget writes UTF-8 text with unmodified newlines.
        # read_existing_output_text subsequently normalizes them and
        # strips an optional UTF-8 BOM. Match exactly that canonical
        # representation without an extra filesystem read: existing
        # one-shot execution mocks need not write an output file.
        canonical_json = (
            result.answer.removeprefix("\ufeff")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )
        context.completed_json_outputs[_filesystem_path_key(output)] = (
            _checkpoint_fingerprint(canonical_json)
        )
    for status in getattr(result, "web_context_statuses", ()):
        print(
            sanitize_terminal_text(
                status,
                multiline=True,
            )
        )
    if output is None:
        print(
            sanitize_terminal_text(
                result.answer,
                multiline=True,
            )
        )
    return result.answer


def _preflight_subflow_batch(
    step: FlowStep,
    *,
    flow: FlowDefinition,
    workspace: Path,
    context: _FlowExecutionContext,
    flow_input: dict[str, Any],
    outputs: dict[str, str],
    output_json: dict[str, bool],
    items: list[Any],
    iteration_ids: list[str | None],
    namespace: str,
    next_stack: tuple[str, ...],
    case_colliding_step_ids: frozenset[str],
    claimed_outputs: dict[str, str],
    reserved_inputs: dict[str, Path],
) -> None:
    """Validate all concrete children before starting the first subflow.

    A transient copy of output claims catches collisions between siblings
    without mutating the live claims until actual execution.
    """
    _set_flow_diagnostic(
        phase="preflight-subflow", flow=flow.source,
        namespace=namespace, step=step.step_id,
    )
    if not (context.flow_cache is not None):
        raise AssertionError("Runtime invariant failed: context.flow_cache is not None")
    child = _load_subflow_definition(
        step,
        workspace=workspace,
        cache=context.flow_cache,
    )
    _validate_subflow_interface(step, child)

    # Preflight the complete concrete subflow batch before the first
    # child starts. Use a copy so execution still performs the real
    # claims, while collisions across siblings/foreach items are
    # detected without any model/tool side effects.
    batch_claims = dict(claimed_outputs)
    for item, iteration_id in zip(items, iteration_ids):
        _set_flow_diagnostic(
            phase="preflight-render-subflow-inputs",
            flow=flow.source, namespace=namespace,
            step=step.step_id, iteration_id=iteration_id,
        )
        child_input = _render_subflow_inputs(
            step,
            item=item,
            iteration_id=iteration_id,
            outputs=outputs,
            output_json=output_json,
            flow_input=flow_input,
        )
        child_namespace = _child_invocation_namespace(
            namespace,
            step,
            iteration_id=iteration_id,
            case_colliding_step_ids=case_colliding_step_ids,
        )
        if not (context.run_start_snapshots is not None):
            raise AssertionError("Runtime invariant failed: context.run_start_snapshots is not None")
        if not (context.preflight_budget is not None):
            raise AssertionError("Runtime invariant failed: context.preflight_budget is not None")
        _preflight_concrete_invocation_outputs(
            child,
            workspace=workspace,
            cache=context.flow_cache,
            flow_input=child_input,
            reserved_inputs=reserved_inputs,
            claimed_outputs=batch_claims,
            namespace=child_namespace,
            run_start_snapshots=context.run_start_snapshots,
            budget=context.preflight_budget,
            call_stack=next_stack,
            compact_markers=context.run_start_compact_markers,
            config_loader=context.dependencies.load_config,
            admin_config_loader=context.dependencies.load_admin_config,
        )


def _preflight_foreach_output_batch(
    step: FlowStep,
    *,
    flow: FlowDefinition,
    workspace: Path,
    context: _FlowExecutionContext,
    flow_input: dict[str, Any],
    prior_outputs: dict[str, str],
    items: list[Any],
    iteration_ids: list[str | None],
    namespace: str,
    claimed_outputs: dict[str, str],
    reserved_inputs: dict[str, Path],
    initial_checkpoint_fingerprints: dict[tuple[str, str], bytes],
) -> tuple[list[Path | None], list[bytes | None]]:
    """Claim and verify an entire foreach output batch before any iteration runs.

    Keep collision checks ahead of all output claims. This preserves the
    existing no-model-side-effects guarantee for a conflicting batch.
    """
    _set_flow_diagnostic(
        phase="preflight-outputs", flow=flow.source,
        namespace=namespace, step=step.step_id,
    )
    label_mode = _effective_step_label(step, flow=flow, workspace=workspace,
        config_loader=context.dependencies.load_config, admin_config_loader=context.dependencies.load_admin_config)
    preflight_outputs = []
    for item, iteration_id in zip(items, iteration_ids):
        _set_flow_diagnostic(
            phase="preflight-resolve-output", flow=flow.source,
            namespace=namespace, step=step.step_id,
            iteration_id=iteration_id,
        )
        output = _output_for_iteration(
            step,
            workspace=workspace,
            item=item,
            iteration_id=iteration_id,
            flow_input=flow_input,
        )
        preflight_outputs.append(output)
    seen_output_keys: set[str] = set()
    for output, iteration_id in zip(preflight_outputs, iteration_ids):
        _set_flow_diagnostic(
            phase="preflight-check-output-path", flow=flow.source,
            namespace=namespace, step=step.step_id,
            iteration_id=iteration_id, output=output,
        )
        if output is None:
            continue
        key = _filesystem_path_key(output)
        if key in seen_output_keys:
            raise ValueError(
                f"Step {step.step_id!r} produces for multiple "
                "foreach items nonunique output paths."
            )
        seen_output_keys.add(key)
    for output, iteration_id in zip(
        preflight_outputs,
        iteration_ids,
    ):
        if not (output is not None):
            raise AssertionError("Runtime invariant failed: output is not None")
        _set_flow_diagnostic(
            phase="preflight-output-collision", flow=flow.source,
            namespace=namespace, step=step.step_id,
            iteration_id=iteration_id, output=output,
        )
        reserved_input = reserved_inputs.get(
            _filesystem_path_key(output)
        )
        if reserved_input is not None:
            raise ValueError(
                f"Output file for step {step.step_id!r} conflicts "
                "with a reserved flow input: "
                f"{reserved_input}"
            )
        _check_ai_companion(step, workspace=workspace, output=output, reserved_inputs=reserved_inputs, mode=label_mode)
        key = _filesystem_path_key(output)
        previous_owner = claimed_outputs.get(key)
        if previous_owner is not None and not step.overwrite_output:
            owner = _output_owner(
                step,
                iteration_id=iteration_id,
            )
            raise ValueError(
                f"Output file {output} is already claimed in this flow run "
                f"by {previous_owner}; {owner} must not reuse the same "
                "output."
            )

    for output, iteration_id in zip(
        preflight_outputs,
        iteration_ids,
    ):
        if not (output is not None):
            raise AssertionError("Runtime invariant failed: output is not None")
        _set_flow_diagnostic(
            phase="preflight-claim-output", flow=flow.source,
            namespace=namespace, step=step.step_id,
            iteration_id=iteration_id, output=output,
        )
        _claim_output(
            claimed_outputs,
            path=output,
            owner=namespace + _output_owner(
                step,
                iteration_id=iteration_id,
            ),
            allow_replace=step.overwrite_output,
        )

    preflight_checkpoint_fingerprints = []
    for item, output, iteration_id in zip(items, preflight_outputs, iteration_ids):
        if not (output is not None):
            raise AssertionError("Runtime invariant failed: output is not None")
        _set_flow_diagnostic(
            phase="preflight-checkpoint-or-output", flow=flow.source,
            namespace=namespace, step=step.step_id,
            iteration_id=iteration_id, output=output,
        )
        expected_fingerprint = _run_start_fingerprint(
            step, output, initial_checkpoint_fingerprints,
            context.run_start_dynamic_checkpoints,
            flow_source=flow.source,
        )
        if expected_fingerprint is not None:
            bound_step = _resolve_step_schema_enums(
                step, outputs=prior_outputs, flow_input=flow_input, item=item,
            )
            if not (bound_step is not None):
                raise AssertionError("Runtime invariant failed: bound_step is not None")
            _verified_preflight_checkpoint(
                bound_step,
                workspace=workspace,
                output=output,
                expected_fingerprint=expected_fingerprint,
                delete_invalid_checkpoints=context.delete_invalid_checkpoints,
                preflight_only=True,
            )
        else:
            _ensure_output_parent_directory(workspace, output)
            prepare_output_target(
                workspace,
                output,
                overwrite=step.overwrite_output,
            )
        preflight_checkpoint_fingerprints.append(
            expected_fingerprint
        )
    return preflight_outputs, preflight_checkpoint_fingerprints


@trace_flow_step("subflow")
async def _execute_subflow_iteration(
    step: FlowStep,
    *,
    flow: FlowDefinition,
    workspace: Path,
    context: _FlowExecutionContext,
    flow_input: dict[str, Any],
    outputs: dict[str, str],
    output_json: dict[str, bool],
    statuses: dict[str, str],
    claimed_outputs: dict[str, str],
    parent_protected_inputs: dict[str, Path],
    completed_child_invocations: set[tuple[str, str | None]],
    item: Any,
    iteration_id: str | None,
    namespace: str,
    next_stack: tuple[str, ...],
    case_colliding_step_ids: frozenset[str],
    effective_flow_excluded_paths: tuple[Path, ...],
    effective_retry_policy: ModelRetryPolicy | None,
    system_prompt_layers: tuple[tuple[str, str], ...] = (),
) -> _FlowResultValue:
    """Execute a prepared child with fresh sibling protections.

    Keep the child's speculative checkpoint reservations out of its inherited
    immutable inputs. The child recomputes its own frontier after entering.
    """
    if not (context.flow_cache is not None):
        raise AssertionError("Runtime invariant failed: context.flow_cache is not None")
    child = _load_subflow_definition(
        step,
        workspace=workspace,
        cache=context.flow_cache,
    )
    _validate_subflow_interface(step, child)
    child_input = _render_subflow_inputs(
        step,
        item=item,
        iteration_id=iteration_id,
        outputs=outputs,
        output_json=output_json,
        flow_input=flow_input,
    )
    child_namespace = _child_invocation_namespace(
        namespace,
        step,
        iteration_id=iteration_id,
        case_colliding_step_ids=case_colliding_step_ids,
    )
    # Preserve parent and orr sibling input protections, but
    # exclude this concrete child's speculative projections.
    # It recomputes its own conditional readers at each frontier.
    child_inherited_inputs = dict(parent_protected_inputs)
    _reserve_future_child_checkpoint_inputs(
        flow, workspace=workspace, cache=context.flow_cache,
        flow_input=flow_input, outputs=outputs,
        output_json=output_json, statuses=statuses,
        reserved_inputs=child_inherited_inputs,
        claimed_outputs=claimed_outputs,
        exclude_invocation=(step.step_id, iteration_id),
        completed_invocations=completed_child_invocations,
    )
    if not child.retain_intermediate:
        cached = compact_checkpoints.read_checkpoint(
            workspace, child.source, child_namespace, child_input,
            context.run_start_compact_markers or {},
            lambda path: _workspace_path(
                workspace, path, purpose="Preserved compact output", must_exist=True,
            ),
            flow_root=child.flow_root, root_identity=invocation.current_identity.get(),
        )
        if cached is not None:
            _claim_compact_preserved_outputs(
                cached, claimed_outputs=claimed_outputs,
                namespace=child_namespace,
                reserved_inputs=child_inherited_inputs,
            )
            if not (context.completed_json_outputs is not None):
                raise AssertionError("Runtime invariant failed: context.completed_json_outputs is not None")
            if not (context.completed_invocation_artifacts is not None):
                raise AssertionError("Runtime invariant failed: context.completed_invocation_artifacts is not None")
            # The checkpoint reader validates *all* preserved outputs
            # before returning. Restore only validated JSON outputs, using
            # the same fingerprints as normal completed steps.
            for preserved_path, fingerprint in cached.preserved_json:
                context.completed_json_outputs[
                    _filesystem_path_key(preserved_path)
                ] = fingerprint
            context.completed_invocation_artifacts[child_namespace] = {
                _filesystem_path_key(path): (path, is_json, allow_replace)
                for path, is_json, allow_replace in cached.preserved_outputs
            }
            return _FlowResultValue(cached.result, cached.is_json)

    child_result = await _run_flow_internal(
        child,
        workspace=workspace,
        context=context,
        flow_input=child_input,
        call_stack=next_stack,
        namespace=child_namespace,
        inherited_excluded_paths=effective_flow_excluded_paths,
        inherited_retry_policy=effective_retry_policy,
        inherited_protected_inputs=child_inherited_inputs,
        inherited_system_prompt_layers=system_prompt_layers,
    )
    if child_result is None:
        raise ValueError(
            f"Subflow {child.source} besitzt no Ergebnis."
        )
    _set_flow_diagnostic(
        phase="aggregate-subflow-result", flow=flow.source,
        namespace=namespace, step=step.step_id,
        iteration_id=iteration_id,
    )
    return child_result


def _prepare_iteration_checkpoint(
    step: FlowStep,
    *,
    flow: FlowDefinition,
    workspace: Path,
    context: _FlowExecutionContext,
    flow_input: dict[str, Any],
    item: Any,
    iteration_id: str | None,
    index: int,
    namespace: str,
    reserved_inputs: dict[str, Path],
    claimed_outputs: dict[str, str],
    preflight_outputs: list[Path | None] | None,
    preflight_checkpoint_fingerprints: list[bytes | None] | None,
    initial_checkpoint_fingerprints: dict[tuple[str, str], bytes],
) -> tuple[Path | None, str | None]:
    """Claim one output and verify its run-start checkpoint before execution."""
    output = (
        preflight_outputs[index - 1]
        if preflight_outputs is not None
        else _output_for_iteration(
            step,
            workspace=workspace,
            item=item,
            iteration_id=iteration_id,
            flow_input=flow_input,
        )
    )
    _set_flow_diagnostic(
        phase="resolve-output", flow=flow.source,
        namespace=namespace, step=step.step_id,
        iteration_id=iteration_id, output=output,
    )
    if output is not None:
        _reject_markdown_source_output_alias(
            step, workspace=workspace, flow_input=flow_input, output=output,
        )
        reserved_input = reserved_inputs.get(
            _filesystem_path_key(output)
        )
        if reserved_input is not None:
            raise ValueError(
                f"Output file for step {step.step_id!r} conflicts "
                "with a reserved flow input: "
                f"{reserved_input}"
            )
        if preflight_outputs is None:
            label_mode = _effective_step_label(step, flow=flow, workspace=workspace,
                config_loader=context.dependencies.load_config, admin_config_loader=context.dependencies.load_admin_config)
            _check_ai_companion(step, workspace=workspace, output=output, reserved_inputs=reserved_inputs, mode=label_mode)
            _claim_output(
                claimed_outputs,
                path=output,
                owner=namespace + _output_owner(
                    step,
                    iteration_id=iteration_id,
                ),
                allow_replace=step.overwrite_output,
            )

    if preflight_checkpoint_fingerprints is not None:
        expected_fingerprint = preflight_checkpoint_fingerprints[index - 1]
    else:
        expected_fingerprint = (
            _run_start_fingerprint(
                step, output, initial_checkpoint_fingerprints,
                context.run_start_dynamic_checkpoints,
                flow_source=flow.source,
            )
            if output is not None
            else None
        )

    _set_flow_diagnostic(
        phase="checkpoint-or-output-preparation", flow=flow.source,
        namespace=namespace, step=step.step_id,
        iteration_id=iteration_id, output=output,
    )
    if expected_fingerprint is not None:
        checkpoint = _verified_preflight_checkpoint(
            step,
            workspace=workspace,
            output=output,
            expected_fingerprint=expected_fingerprint,
            delete_invalid_checkpoints=context.delete_invalid_checkpoints,
        )
    else:
        checkpoint = None
        if output is not None and preflight_outputs is None:
            if step.filesystem_operation is not None and step.filesystem_operation["kind"] == "inventory":
                directory = _render_input_text(
                    step.filesystem_operation["directory"], flow_input,
                )
                inventory_root = _workspace_directory(workspace, directory)
                if output == inventory_root or inventory_root in output.parents:
                    raise ValueError(
                        "Inventory output must not be inside the inventoried directory."
                    )
            _ensure_output_parent_directory(workspace, output)
            prepare_output_target(
                workspace,
                output,
                overwrite=step.overwrite_output,
            )
    return output, checkpoint


def _resolve_iteration_previous_output(
    step: FlowStep,
    *,
    workspace: Path,
    output: Path | None,
    invocation_known_at_run_start: bool,
    initial_previous_output_fingerprints: dict[tuple[str, str], bytes | None],
) -> str | None:
    """Read only a verified run-start snapshot, never a mid-run output."""
    try:
        if (
            not invocation_known_at_run_start
            and _uses_previous_output(step)
        ):
            previous_output = None
        else:
            previous_output = _previous_output_from_snapshot(
                step,
                workspace=workspace,
                output=output,
                fingerprints=initial_previous_output_fingerprints,
            )
    except ValueError as exc:
        if step.foreach is not None and _uses_previous_output(step):
            raise ValueError(
                f"{exc} For foreach, the source must be entirely derivable from "
                "run-start checkpoints."
            ) from exc
        raise
    return previous_output


@trace_flow_invocation
async def _run_flow_internal(
    flow: FlowDefinition,
    *,
    workspace: Path,
    context: _FlowExecutionContext,
    flow_input: dict[str, Any],
    call_stack: tuple[str, ...],
    namespace: str,
    inherited_excluded_paths: tuple[Path, ...],
    inherited_retry_policy: ModelRetryPolicy | None,
    inherited_protected_inputs: dict[str, Path] | None = None,
    inherited_system_prompt_layers: tuple[tuple[str, str], ...] = (),
) -> _FlowResultValue | None:
    flow_key = _filesystem_path_key(flow.source)
    if flow_key in call_stack:
        raise ValueError("Cyclic subflow invocation detected.")
    if len(call_stack) >= MAX_SUBFLOW_DEPTH:
        raise ValueError(
            f"Maximum subflow depth of {MAX_SUBFLOW_DEPTH} exceeded."
        )

    expected_inputs = set(flow.inputs)
    provided_inputs = set(flow_input)
    if expected_inputs != provided_inputs:
        missing = sorted(expected_inputs - provided_inputs)
        unknown = sorted(provided_inputs - expected_inputs)
        parts: list[str] = []
        if missing:
            parts.append("missing: " + ", ".join(missing))
        if unknown:
            parts.append("unknown: " + ", ".join(unknown))
        raise ValueError(
            f"Flow inputs for {flow.source} do not match the declaration "
            f"({'; '.join(parts)})."
        )

    next_stack = (*call_stack, flow_key)
    flow_dir = flow.source.parent
    effective_flow_excluded_paths = tuple(
        dict.fromkeys((*inherited_excluded_paths, *flow.excluded_paths))
    )
    outputs: dict[str, str] = {}
    output_json: dict[str, bool] = {}
    # Own JSON intermediates can be removed; descendant outputs are always
    # dependencies and must be retained and verified by the parent marker.
    own_checkpoint_files: list[tuple[str, Path, bool, bool]] = []
    child_output_artifacts: dict[str, tuple[Path, bool, bool]] = {}
    # Track writes in execution order. Child artifacts may be overwritten by
    # later local steps (or vice versa), while their retention requirement
    # remains in force. Metadata must always describe the final writer.
    last_written_artifacts: dict[str, tuple[Path, bool, bool]] = {}
    claimed_outputs = context.claimed_outputs
    reserved_inputs = context.reserved_inputs
    if not (claimed_outputs is not None):
        raise AssertionError("Runtime invariant failed: claimed_outputs is not None")
    if not (reserved_inputs is not None):
        raise AssertionError("Runtime invariant failed: reserved_inputs is not None")
    _reserve_checkpoint_status_inputs(
        flow, workspace=workspace, flow_input=flow_input,
        reserved_inputs=reserved_inputs, claimed_outputs=claimed_outputs,
    )

    if not (context.run_start_snapshots is not None):
        raise AssertionError("Runtime invariant failed: context.run_start_snapshots is not None")
    run_start_snapshot = context.run_start_snapshots.get(namespace)
    invocation_known_at_run_start = run_start_snapshot is not None
    if run_start_snapshot is None:
        run_start_snapshot = _RunStartSnapshot(
            checkpoint_fingerprints={},
            checkpoint_paths=(),
            previous_output_fingerprints={},
            available_outputs={},
            output_json={},
        )
    initial_checkpoint_fingerprints = (
        run_start_snapshot.checkpoint_fingerprints
    )
    initial_checkpoint_paths = run_start_snapshot.checkpoint_paths
    initial_previous_output_fingerprints = (
        run_start_snapshot.previous_output_fingerprints
    )
    case_colliding_step_ids = _case_colliding_step_ids(
        flow,
        workspace=workspace,
    )

    # Resolve defaults per invocation, never by mutating cached flow definitions.
    # Root [retry] replaces the inherited policy; step-level partial overrides
    # keep all unspecified values from that effective flow default.
    flow_retry_policy = (
        flow.retry_policy
        if flow.retry_policy is not None
        else inherited_retry_policy
    )
    flow_system_prompt_layers = _extend_system_prompt(
        inherited_system_prompt_layers, flow.system_prompt,
    )
    statuses: dict[str, str] = {}
    completed_child_invocations: set[tuple[str, str | None]] = set()
    for step in flow.steps:
        # Speculative checkpoint inputs belong to this execution frontier,
        # never to the permanent reservation table. Reevaluate them after
        # every completed step so mutually exclusive branches can write.
        reserved_inputs = dict(context.reserved_inputs)
        reserved_inputs.update(inherited_protected_inputs or {})
        _reserve_conditional_checkpoint_status_inputs(
            flow, workspace=workspace, flow_input=flow_input,
            outputs=outputs, output_json=output_json, statuses=statuses,
            reserved_inputs=reserved_inputs, claimed_outputs=claimed_outputs,
        )
        # Keep this pre-projection scope separate from descendants'
        # speculative reservations; a child cannot inherit its own stale
        # predictions as immutable protection.
        parent_protected_inputs = dict(reserved_inputs)
        if not (context.flow_cache is not None):
            raise AssertionError("Runtime invariant failed: context.flow_cache is not None")
        _reserve_future_child_checkpoint_inputs(
            flow, workspace=workspace, cache=context.flow_cache,
            flow_input=flow_input, outputs=outputs, output_json=output_json,
            statuses=statuses, reserved_inputs=reserved_inputs,
            claimed_outputs=claimed_outputs,
            completed_invocations=completed_child_invocations,
        )
        step_condition = _evaluate_when(
            step.when, outputs=outputs, statuses=statuses,
            flow_input=flow_input,
            output_json=output_json,
        ) if not _when_uses_item(step.when) else _evaluate_when(
            step.when, outputs=outputs, statuses=statuses,
            flow_input=flow_input, allow_unknown=True,
            output_json=output_json,
        )
        if step_condition is False:
            statuses[step.step_id] = "skipped"
            print(f"Flow step {namespace}{step.step_id}: skipped (when=false)")
            continue
        _set_flow_diagnostic(
            phase="prepare-step", flow=flow.source,
            namespace=namespace, step=step.step_id,
        )
        effective_retry_policy = _effective_step_retry_policy(
            step, flow_retry_policy,
        )
        step_system_prompt_layers = _extend_system_prompt(
            flow_system_prompt_layers, step.system_prompt,
        )
        items, iteration_ids = _eligible_step_iterations(
            step, outputs=outputs, statuses=statuses,
            flow_input=flow_input, output_json=output_json,
        )
        if _when_uses_item(step.when) and not items:
            statuses[step.step_id] = "skipped"
            print(f"Flow step {namespace}{step.step_id}: skipped (when=false)")
            continue

        preflight_outputs: list[Path | None] | None = None
        preflight_checkpoint_fingerprints: list[bytes | None] | None = None

        if step.flow is not None:
            _preflight_subflow_batch(
                step, flow=flow, workspace=workspace,
                context=context, flow_input=flow_input,
                outputs=outputs, output_json=output_json,
                items=items, iteration_ids=iteration_ids,
                namespace=namespace, next_stack=next_stack,
                case_colliding_step_ids=case_colliding_step_ids,
                claimed_outputs=claimed_outputs,
                reserved_inputs=reserved_inputs,
            )

        if (
            step.flow is None
            and step.foreach is not None
            and step.output is not None
        ):
            preflight_outputs, preflight_checkpoint_fingerprints = (
                _preflight_foreach_output_batch(
                    step, flow=flow, workspace=workspace,
                    context=context, flow_input=flow_input,
                    prior_outputs=outputs, items=items, iteration_ids=iteration_ids,
                    namespace=namespace, claimed_outputs=claimed_outputs,
                    reserved_inputs=reserved_inputs,
                    initial_checkpoint_fingerprints=initial_checkpoint_fingerprints,
                )
            )

        iteration_answers: list[tuple[str, bool]] = []
        foreach_parts: list[str] = []
        foreach_payload_bytes = 0

        def record_iteration_answer(
            answer: str,
            answer_is_json: bool,
            iteration_id: str | None,
        ) -> None:
            nonlocal foreach_payload_bytes
            if step.foreach is None:
                iteration_answers.append((answer, answer_is_json))
                return
            if not (iteration_id is not None):
                raise AssertionError("Runtime invariant failed: iteration_id is not None")
            foreach_payload_bytes = _append_foreach_iteration(
                step,
                parts=foreach_parts,
                payload_bytes=foreach_payload_bytes,
                iteration_id=iteration_id,
                answer=answer,
                answer_is_json=answer_is_json,
            )

        for index, (item, iteration_id) in enumerate(
            zip(items, iteration_ids),
            start=1,
        ):
            _set_flow_diagnostic(
                phase="execute", flow=flow.source,
                namespace=namespace, step=step.step_id,
                iteration_id=iteration_id,
            )
            suffix = (
                f" [{index}/{len(items)}; id={iteration_id}]"
                if step.foreach is not None
                else ""
            )
            display_name = namespace + step.step_id
            print(
                sanitize_terminal_text(
                    f"Flow step {display_name}{suffix}",
                    multiline=False,
                    escape_invisible_formatting=True,
                    escape_literal_backslashes=True,
                )
            )

            if step.flow is not None:
                child_result = await _execute_subflow_iteration(
                    step, flow=flow, workspace=workspace, context=context,
                    flow_input=flow_input, outputs=outputs,
                    output_json=output_json, statuses=statuses,
                    claimed_outputs=claimed_outputs,
                    parent_protected_inputs=parent_protected_inputs,
                    completed_child_invocations=completed_child_invocations,
                    item=item, iteration_id=iteration_id,
                    namespace=namespace, next_stack=next_stack,
                    case_colliding_step_ids=case_colliding_step_ids,
                    effective_flow_excluded_paths=effective_flow_excluded_paths,
                    effective_retry_policy=effective_retry_policy,
                    system_prompt_layers=step_system_prompt_layers,
                )
                record_iteration_answer(
                    child_result.text, child_result.is_json, iteration_id,
                )
                completed_child_invocations.add((step.step_id, iteration_id))
                child_namespace = _child_invocation_namespace(
                    namespace, step, iteration_id=iteration_id,
                    case_colliding_step_ids=case_colliding_step_ids,
                )
                if not (context.completed_invocation_artifacts is not None):
                    raise AssertionError("Runtime invariant failed: context.completed_invocation_artifacts is not None")
                child_artifacts = context.completed_invocation_artifacts.get(
                    child_namespace
                )
                if child_artifacts is None:
                    raise ValueError(
                        f"Missing completed artifact inventory for child "
                        f"invocation {child_namespace!r}."
                    )
                child_output_artifacts.update(child_artifacts)
                last_written_artifacts.update(child_artifacts)
                continue

            effective_step = _resolve_step_schema_enums(
                step, outputs=outputs, flow_input=flow_input, item=item,
            )
            if not (effective_step is not None):
                raise AssertionError("Runtime invariant failed: effective_step is not None")
            output, checkpoint = _prepare_iteration_checkpoint(
                effective_step, flow=flow, workspace=workspace, context=context,
                flow_input=flow_input, item=item, iteration_id=iteration_id,
                index=index, namespace=namespace, reserved_inputs=reserved_inputs,
                claimed_outputs=claimed_outputs,
                preflight_outputs=preflight_outputs,
                preflight_checkpoint_fingerprints=preflight_checkpoint_fingerprints,
                initial_checkpoint_fingerprints=initial_checkpoint_fingerprints,
            )

            if checkpoint is not None and effective_step.output_validator is not None:
                if not (output is not None):
                    raise AssertionError("Runtime invariant failed: output is not None")
                checkpoint = await _validate_model_checkpoint(
                    effective_step, workspace=workspace, output=output,
                    checkpoint=checkpoint, context=context, flow_input=flow_input,
                    item=item, iteration_id=iteration_id,
                )
            if checkpoint is not None:
                if not (output is not None):
                    raise AssertionError("Runtime invariant failed: output is not None")
                if not (context.completed_json_outputs is not None):
                    raise AssertionError("Runtime invariant failed: context.completed_json_outputs is not None")
                context.completed_json_outputs[_filesystem_path_key(output)] = (
                    _checkpoint_fingerprint(checkpoint)
                )
                print(
                    sanitize_terminal_text(
                        f"Flow step {display_name}{suffix}: "
                        f"existing JSON checkpoint used: {output}",
                        multiline=False,
                        escape_invisible_formatting=True,
                        escape_literal_backslashes=True,
                    )
                )
                own_checkpoint_files.append((
                    step.step_id, output, True, step.overwrite_output,
                ))
                last_written_artifacts[_filesystem_path_key(output)] = (
                    output, True, step.overwrite_output,
                )
                if step.prompt_file is not None:
                    companion = matching_ai_sidecar(workspace, output)
                    if companion is not None:
                        own_checkpoint_files.append((step.step_id, companion, True, step.overwrite_output))
                        last_written_artifacts[_filesystem_path_key(companion)] = (companion, True, step.overwrite_output)
                record_iteration_answer(
                    checkpoint,
                    True,
                    iteration_id,
                )
                continue

            previous_output = _resolve_iteration_previous_output(
                step, workspace=workspace, output=output,
                invocation_known_at_run_start=invocation_known_at_run_start,
                initial_previous_output_fingerprints=initial_previous_output_fingerprints,
            )

            if output is not None:
                is_json_output = step.response_format == "json"
                own_checkpoint_files.append((
                    step.step_id, output, is_json_output,
                    step.overwrite_output,
                ))
                last_written_artifacts[_filesystem_path_key(output)] = (
                    output, is_json_output, step.overwrite_output,
                )

            if step.filesystem_operation is not None:
                answer = _execute_filesystem_step(
                    step, workspace=workspace, flow_input=flow_input,
                    output=output, context=context,
                )
                record_iteration_answer(answer, True, iteration_id)
                continue

            if step.skill_script is not None or step.skill_context_inventory is not None:
                answer = await _execute_native_skill_step(
                    step, flow=flow, workspace=workspace, flow_input=flow_input,
                    item=item, iteration_id=iteration_id, output=output,
                    context=context, outputs=outputs,
                )
                record_iteration_answer(answer, step.response_format == "json", iteration_id)
                continue

            if step.python_script is not None:
                answer = await _execute_python_step(
                    step, workspace=workspace, flow_input=flow_input,
                    item=item, iteration_id=iteration_id, output=output,
                    context=context,
                )
                record_iteration_answer(answer, True, iteration_id)
                continue

            if step.json_operation is not None:
                answer = _execute_json_step(
                    step, outputs=outputs, workspace=workspace, flow=flow,
                    namespace=namespace, flow_input=flow_input,
                    item=item, iteration_id=iteration_id,
                    output=output, context=context,
                )
                record_iteration_answer(answer, True, iteration_id)
                continue

            answer = await _execute_model_iteration(
                effective_step, flow=flow, workspace=workspace, context=context,
                namespace=namespace, index=index, item=item,
                iteration_id=iteration_id, output=output,
                previous_output=previous_output, outputs=outputs,
                flow_input=flow_input,
                effective_flow_excluded_paths=effective_flow_excluded_paths,
                effective_retry_policy=effective_retry_policy,
                reserved_inputs=reserved_inputs,
                initial_checkpoint_paths=initial_checkpoint_paths,
                case_colliding_step_ids=case_colliding_step_ids,
                system_prompt_layers=step_system_prompt_layers,
            )
            if output is not None:
                companion = matching_ai_sidecar(workspace, output)
                if companion is not None:
                    is_json_output = step.response_format == "json"
                    own_checkpoint_files.append((step.step_id, companion, is_json_output, step.overwrite_output))
                    last_written_artifacts[_filesystem_path_key(companion)] = (companion, is_json_output, step.overwrite_output)
            record_iteration_answer(
                answer, step.response_format == "json", iteration_id,
            )

        if step.foreach is None:
            if not (len(iteration_answers) == 1):
                raise AssertionError("Runtime invariant failed: len(iteration_answers) == 1")
            outputs[step.step_id] = iteration_answers[0][0]
            output_json[step.step_id] = iteration_answers[0][1]
        else:
            outputs[step.step_id] = _finish_foreach_output(
                foreach_parts
            )
            output_json[step.step_id] = True
        statuses[step.step_id] = "completed"

    final_result = _flow_result_value(flow, outputs, output_json)
    if not flow.retain_intermediate and final_result is not None:
        preserved_ids = set(flow.checkpoint_preserve_steps)
        for selector in (flow.result, flow.result_fallback):
            if selector:
                match = _FOREACH.fullmatch(selector)
                if match:
                    preserved_ids.add(match.group(1))
        # Classify by physical output path rather than step identity: a
        # later overwrite may reuse an earlier intermediate path. Retention
        # always wins, regardless of which step last wrote the file.
        owned: dict[str, tuple[Path, bool, bool, bool]] = {}
        for step_id, path, is_json, allow_replace in own_checkpoint_files:
            key = _filesystem_path_key(path)
            # Non-JSON output files are published artifacts, not disposable
            # JSON resume checkpoints. Never delete them automatically.
            retain = (
                step_id in preserved_ids
                or not is_json
                or key in (context.reserved_inputs or {})
            )
            previous = owned.get(key)
            owned[key] = (
                path,
                retain or (previous[1] if previous else False),
                is_json, allow_replace,
            )
        # Retain every published descendant artifact, including outputs of
        # non-compact children. The enclosing marker is invalid if any child
        # artifact subsequently disappears or changes.
        for key in child_output_artifacts:
            # Child outputs are mandatory artifacts, but their metadata can
            # become stale if a subsequent parent step overwrites the path.
            # Preserve the path while using the actual final writer's format
            # and overwrite permission.
            path, is_json, allow_replace = last_written_artifacts[key]
            owned[key] = (path, True, is_json, allow_replace)
        for key, (path, retain, is_json, allow_replace) in tuple(owned.items()):
            if is_sidecar(path):
                primary = path.with_name(path.name[:-len(".ai-meta.json")])
                primary_entry = owned.get(_filesystem_path_key(primary))
                if primary_entry is not None:
                    if matching_ai_sidecar(workspace, primary) != path:
                        del owned[key]
                        continue
                    owned[key] = (path, primary_entry[1] or retain, is_json, allow_replace)
        preserve: list[dict[str, Any]] = []
        intermediate: list[tuple[Path, str]] = []
        retained_artifacts: dict[str, tuple[Path, bool, bool]] = {}
        for path, retain, is_json, allow_replace in owned.values():
            if not path.is_file():
                if retain:
                    raise ValueError(
                        f"Required compact flow result/output does not exist: {path}"
                    )
                continue
            checked = _workspace_path(
                workspace, path, purpose="Compact checkpoint output", must_exist=True,
            )
            source_text = read_existing_output_text(
                workspace, checked, max_bytes=MAX_STRUCTURED_OUTPUT_BYTES,
            )
            digest = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
            if retain:
                preserve.append({
                    "path": checked.relative_to(workspace).as_posix(),
                    "sha256": digest,
                    "is_json": is_json,
                    "allow_replace": allow_replace,
                })
                retained_artifacts[_filesystem_path_key(checked)] = (
                    checked, is_json, allow_replace,
                )
            else:
                intermediate.append((checked, digest))
        compact_checkpoints.write_checkpoint(
            workspace, flow.source, namespace, flow_input,
            final_result.text, final_result.is_json, preserve,
            lambda path: _ensure_output_parent_directory(workspace, path),
            flow_root=flow.flow_root, root_identity=invocation.current_identity.get(),
        )
        compact_checkpoints.cleanup_files(
            workspace, intermediate,
            lambda path: _workspace_path(
                workspace, path, purpose="Compact cleanup", must_exist=True,
            ),
        )
        if not (context.completed_invocation_artifacts is not None):
            raise AssertionError("Runtime invariant failed: context.completed_invocation_artifacts is not None")
        context.completed_invocation_artifacts[namespace] = retained_artifacts
    else:
        # A non-compact invocation may still be enclosed by a compact parent.
        # Its outputs are external dependencies, never subject to parent
        # cleanup, and must participate in the parent's completion validation.
        artifacts: dict[str, tuple[Path, bool, bool]] = {}
        for key, (path, is_json, allow_replace) in last_written_artifacts.items():
            if is_sidecar(path):
                primary = path.with_name(path.name[:-len(".ai-meta.json")])
                if matching_ai_sidecar(workspace, primary) != path:
                    continue
            if path.is_file():
                checked = _workspace_path(
                    workspace, path, purpose="Child output", must_exist=True,
                )
                artifacts[key] = (checked, is_json, allow_replace)
        if not (context.completed_invocation_artifacts is not None):
            raise AssertionError("Runtime invariant failed: context.completed_invocation_artifacts is not None")
        context.completed_invocation_artifacts[namespace] = artifacts
    return final_result


async def run_flow(
    flow: FlowDefinition,
    *,
    workspace: Path,
    dependencies: ExecutionDependencies | None = None,
    approval_callback: ApprovalCallback | None = None,
    user_message_callback: UserMessageCallback | None = _show_mcp_user_message,
    delete_invalid_checkpoints: bool = False,
    flow_input: dict[str, Any] | None = None,
) -> None:
    workspace = workspace.expanduser().resolve()
    if flow.workspace_root is not None and flow.workspace_root != workspace:
        raise ValueError("Flow was loaded for a different fixed workspace.")
    inputs = invocation.validate_inputs(flow.inputs, flow_input, defaults=flow.input_defaults)
    identity = invocation.identity(flow.source, flow.flow_root, workspace, inputs)
    token = invocation.current_identity.set(identity)
    try:
        await _run_flow_impl(
            flow, workspace=workspace, dependencies=dependencies,
            approval_callback=approval_callback, user_message_callback=user_message_callback,
            delete_invalid_checkpoints=delete_invalid_checkpoints, flow_input=inputs,
        )
    finally:
        invocation.current_identity.reset(token)


async def _run_flow_impl(
    flow: FlowDefinition, *, workspace: Path,
    dependencies: ExecutionDependencies | None,
    approval_callback: ApprovalCallback | None,
    user_message_callback: UserMessageCallback | None,
    delete_invalid_checkpoints: bool,
    flow_input: dict[str, Any],
) -> None:
    deps = dependencies or ExecutionDependencies()
    # Use the same explicit-config discovery as flow logging. Flows with
    # explicit step configs must not access the unrelated default user config.
    # Each model step's own agent scope still controls whether it is traced.
    has_model_step, config_source = _discover_initial_flow_model_config(
        flow, workspace=workspace,
    )
    # Deterministic-only flows do not use agents and must remain independent
    # of any default model configuration (which may be absent or malformed).
    flow_telemetry = TelemetryConfig()
    if has_model_step:
        selected_path = config_source[0] if config_source is not None else None
        # Match prepare_agent(): apply workspace overrides to the selected
        # explicit/default model config, including telemetry.enabled.
        from cli_agent.settings.project_config import read_project_overrides
        selected_config = (
            load_config(selected_path, workspace=workspace)
            if read_project_overrides(workspace)
            else deps.load_config(selected_path)
        )
        flow_telemetry = getattr(selected_config, "telemetry", TelemetryConfig())
        if flow_telemetry.enabled:
            flow_telemetry = effective_telemetry(flow_telemetry, deps.load_admin_config())
        configure_telemetry(flow_telemetry)
    cache = {_filesystem_path_key(flow.source): flow}
    validation_budget = _SubflowTraversalBudget()
    validate_flow(
        flow,
        workspace=workspace,
        config_loader=deps.load_config,
        admin_config_loader=deps.load_admin_config,
        _cache=cache,
        _budget=validation_budget,
        delete_invalid_checkpoints=delete_invalid_checkpoints,
    )
    _set_flow_diagnostic(phase="collect-reserved-inputs", flow=flow.source)
    reserved_inputs = _collect_reserved_flow_input_paths(
        flow,
        workspace=workspace,
        cache=cache,
        budget=_SubflowTraversalBudget(),
    )
    _set_flow_diagnostic(phase="compact-checkpoint-snapshot", flow=flow.source)
    # Preserve the zero-overhead/default behavior for workflows that have
    # not opted into compact child checkpoints.
    compact_markers = (
        compact_checkpoints.snapshot_markers(workspace)
        if any(not child.retain_intermediate for child in cache.values())
        else {}
    )
    _set_flow_diagnostic(phase="run-start-snapshot", flow=flow.source)
    run_start_snapshots, run_start_checkpoint_paths = (
        _capture_run_start_snapshots(
            workspace=workspace,
            root_flow=flow,
            cache=cache,
            flow_input=flow_input,
            # Capture guaranteed-active concrete descendant checkpoint inputs
            # before earlier writers can overwrite them.
            reserved_inputs=reserved_inputs,
            compact_markers=compact_markers,
            delete_invalid_checkpoints=delete_invalid_checkpoints,
            config_loader=deps.load_config, admin_config_loader=deps.load_admin_config,
        )
    )
    known_fingerprints: dict[str, bytes] = {}
    for snapshot in run_start_snapshots.values():
        for (_, path_key), fingerprint in snapshot.checkpoint_fingerprints.items():
            known_fingerprints[path_key] = fingerprint
        for (_, path_key), fingerprint in snapshot.previous_output_fingerprints.items():
            if fingerprint is not None:
                known_fingerprints[path_key] = fingerprint

    _set_flow_diagnostic(phase="dynamic-checkpoint-discovery", flow=flow.source)
    dynamic_fingerprints, dynamic_paths = (
        _snapshot_dynamic_checkpoint_candidates(
            workspace=workspace,
            cache=cache,
            known_checkpoint_fingerprints=known_fingerprints,
            max_snapshot_bytes=flow.checkpoint_snapshot_max_bytes,
            max_candidates=flow.checkpoint_max_candidates,
        )
    )
    context = _FlowExecutionContext(
        dependencies=deps,
        approval_callback=approval_callback,
        user_message_callback=user_message_callback,
        reserved_inputs=reserved_inputs,
        flow_cache=cache,
        run_start_snapshots=run_start_snapshots,
        run_start_checkpoint_paths=tuple(
            dict.fromkeys((*run_start_checkpoint_paths, *dynamic_paths))
        ),
        run_start_dynamic_checkpoints=dynamic_fingerprints,
        run_start_compact_markers=compact_markers,
        delete_invalid_checkpoints=delete_invalid_checkpoints,
    )
    if not flow.retain_intermediate:
        # The root may itself declare a public result. Honor its completion
        # record exactly like a child; never execute a compact root twice.
        completed = compact_checkpoints.read_checkpoint(
            workspace, flow.source, "", flow_input, compact_markers,
            lambda path: _workspace_path(
                workspace, path, purpose="Preserved compact output", must_exist=True,
            ),
            flow_root=flow.flow_root, root_identity=invocation.current_identity.get(),
        )
        if completed is not None:
            return
    _set_flow_diagnostic(phase="execute-flow", flow=flow.source)
    with telemetry_scope(flow_telemetry):
        await _run_flow_internal(
            flow,
            workspace=workspace,
            context=context,
            flow_input=flow_input,
            call_stack=(),
            namespace="",
            inherited_excluded_paths=(),
            inherited_retry_policy=None,
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli-agent-flow",
        description=(
            "Run deterministic multi-step cli-agent workflows "
            "in one fixed workspace."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
    )
    for name in ("validate", "run"):
        sub = subparsers.add_parser(name)
        sub.add_argument("flow", type=Path)
        sub.add_argument("--flow-root", type=Path, help="Fixed root for flow definitions, prompts, schemas and scripts (default: workspace).")
        sub.add_argument("--input-file", type=Path, help="Workspace-relative TOML or JSON object with root flow inputs.")
        sub.add_argument("--input", action="append", default=[], metavar="NAME=VALUE", help="Root input string; repeatable, overrides input-file values.")
        sub.add_argument("--input-json", action="append", default=[], metavar="NAME=JSON", help="Root input JSON value; repeatable, overrides input-file values.")
        sub.add_argument(
            "--debug",
            action="store_true",
            help="Also display the complete traceback on failure.",
        )
        sub.add_argument(
            "--workspace",
            type=Path,
            default=Path.cwd(),
            help=(
                "Fixed workspace for the complete flow "
                "(default: current directory)."
            ),
        )
        if name == "run":
            sub.add_argument(
                "--delete-invalid-checkpoints", "--delete-invalide-checkpoints",
                action="store_true",
                help="Delete and regenerate existing JSON checkpoints that do not match the current output_schema.",
            )
    return parser


def _discover_initial_flow_model_config(
    flow: FlowDefinition,
    *,
    workspace: Path,
) -> tuple[bool, tuple[Path, Path, str] | None]:
    """Discover whether a model config is needed and which one to preload.

    (False, None) means a fully deterministic flow with no model invocations
    (including nested subflows), and must not load any config.
    (True, None) means a model step uses the default config.
    (True, explicit) means all model steps inspected have explicit configs.
    Traverse the bounded subflow graph with the same protections as logging.
    """
    cache = {_filesystem_path_key(flow.source): flow}
    visited: set[str] = set()
    pending = [(flow, 0)]
    first_explicit: tuple[Path, Path, str] | None = None
    while pending:
        current, depth = pending.pop()
        if depth >= MAX_SUBFLOW_DEPTH:
            raise ValueError(
                f"Maximum subflow depth of {MAX_SUBFLOW_DEPTH} exceeded."
            )
        key = _filesystem_path_key(current.source)
        if key in visited:
            continue
        visited.add(key)
        if len(visited) > MAX_SUBFLOW_GRAPH_EXPANSIONS:
            raise ValueError("Subflow logging configuration discovery exceeds the limit.")
        for step in current.steps:
            _set_flow_diagnostic(
                phase="discover-logging-config",
                flow=current.source, step=step.step_id,
            )
            if step.flow is not None:
                if depth + 1 >= MAX_SUBFLOW_DEPTH:
                    raise ValueError(
                        f"Maximum subflow depth of {MAX_SUBFLOW_DEPTH} exceeded."
                    )
                pending.append((
                    _load_subflow_definition(
                        step,
                        workspace=workspace,
                        cache=cache,
                    ),
                    depth + 1,
                ))
            elif step.json_operation is not None or step.filesystem_operation is not None or step.python_script is not None or step.skill_script is not None or step.skill_context_inventory is not None:
                continue
            elif step.config is None:
                return True, None
            elif first_explicit is None:
                first_explicit = (
                    _resolve_config(step, flow_dir=current.source.parent),
                    current.source,
                    step.step_id,
                )
    return first_explicit is not None, first_explicit


def _initial_flow_logging_config(
    flow: FlowDefinition,
    *,
    workspace: Path,
) -> tuple[Path, Path, str] | None:
    """Preserve flow CLI logging's existing config discovery contract."""
    _, selected_config = _discover_initial_flow_model_config(
        flow, workspace=workspace,
    )
    return selected_config


def main() -> None:
    args = build_parser().parse_args()
    workspace = args.workspace.expanduser().resolve()
    _flow_diagnostic_context.set(_FlowDiagnosticState())
    logging_initialized = False
    try:
        _set_flow_diagnostic(phase="load-flow", flow=args.flow)
        flow = load_flow(
            args.flow,
            workspace=workspace,
            **({"flow_root": args.flow_root} if getattr(args, "flow_root", None) is not None else {}),
        )
        input_path = None
        if getattr(args, "input_file", None) is not None:
            input_path = _flow_resource_path(workspace, args.input_file, purpose="Flow input file")
            flow = replace(flow, invocation_input_file=input_path)
        supplied_inputs = invocation.load_inputs(input_path, getattr(args, "input", []), getattr(args, "input_json", []))
        if supplied_inputs or getattr(flow, "inputs", ()) or input_path is not None:
            supplied_inputs = invocation.validate_inputs(flow.inputs, supplied_inputs, defaults=getattr(flow, "input_defaults", {}))
        _set_flow_diagnostic(phase="configure-logging", flow=flow.source)
        config_source = (
            _initial_flow_logging_config(flow, workspace=workspace)
            if isinstance(flow, FlowDefinition)
            else None
        )
        if config_source is None:
            config = load_config()
        else:
            config_path, config_flow, config_step = config_source
            _set_flow_diagnostic(
                phase="configure-step-logging",
                flow=config_flow, step=config_step,
            )
            if not config_path.exists():
                raise ValueError(
                    f"Configuration for step {config_step!r} "
                    f"does not exist: {config_path}"
                )
            if not config_path.is_file():
                raise ValueError(
                    f"Configuration for step {config_step!r} "
                    f"is not a file: {config_path}"
                )
            try:
                config = load_config(config_path)
            except Exception as exc:
                raise ValueError(
                    f"Configuration for step {config_step!r} "
                    f"is invalid: {exc}"
                ) from exc
        configure_logging(config.logging)
        logging_initialized = True
        _set_flow_diagnostic(phase="validate-flow", flow=flow.source)
        if args.command == "validate" or not args.delete_invalid_checkpoints:
            validate_flow(
                flow,
                workspace=workspace,
                **({"flow_input": supplied_inputs} if args.command == "validate" and (supplied_inputs or getattr(flow, "flow_root", None) is not None) else {}),
            )
        if args.command == "validate":
            print(
                sanitize_terminal_text(
                    f"Flow valid: {flow.source} "
                    f"({len(flow.steps)} steps, "
                    f"Workspace: {workspace})",
                    multiline=False,
                    escape_invisible_formatting=True,
                    escape_literal_backslashes=True,
                )
            )
            return
        asyncio.run(
            run_flow(
                flow,
                workspace=workspace,
                approval_callback=approve_tool_call,
                **({"delete_invalid_checkpoints": True} if args.delete_invalid_checkpoints else {}),
                **({"flow_input": supplied_inputs} if supplied_inputs else {}),
            )
        )
    except Exception as exc:
        state = _flow_diagnostic_context.get()
        details = state.details if state is not None else ""
        if isinstance(exc, OSError):
            operation_path = exc.filename or getattr(exc, "filename2", None)
            if operation_path is not None:
                details += f" | os_path={operation_path}"
            if exc.errno is not None:
                details += f" | errno={exc.errno}"
            if getattr(exc, "winerror", None) is not None:
                details += f" | winerror={exc.winerror}"
        message = f"{type(exc).__name__}: {exc}"
        if details:
            message += f"\nFlow-Diagnose: {details}"
        print(
            "Error: " + sanitize_terminal_text(
                message, multiline=True,
                escape_invisible_formatting=True,
            ),
            file=sys.stderr,
        )
        # A failed logging setup may leave no handler. Avoid Python's
        # lastResort/root-handler fallback, which bypasses terminal sanitization.
        active_logger = logging.getLogger("cli_agent")
        if (
            logging_initialized
            and active_logger.handlers
            and active_logger.isEnabledFor(logging.ERROR)
        ):
            _flow_logger.error("flow_failed %s error_type=%s", details, type(exc).__name__)
        if args.debug:
            traceback_text = "".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            )
            print(
                sanitize_terminal_text(
                    traceback_text,
                    multiline=True,
                    escape_invisible_formatting=True,
                ),
                end="",
                file=sys.stderr,
            )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
