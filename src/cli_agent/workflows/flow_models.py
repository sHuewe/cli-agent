"""Validated Flow definition value objects and run-start snapshot data."""
from __future__ import annotations
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from cli_agent.models.model import ModelRetryPolicy

@dataclass(frozen=True)
class JsonInputSpec:
    path: str
    iterate: str | None = None


@dataclass(frozen=True)
class FlowSystemPrompt:
    path: Path
    mode: str
    text: str = field(repr=False)


@dataclass(frozen=True)
class FlowStep:
    step_id: str
    config: Path | None
    model: str | None
    prompt_file: Path | None
    flow: Path | None
    flow_input: dict[str, Any]
    context_files: tuple[Path, ...]
    add_web_context: tuple[str, ...]
    output: str | None
    overwrite_output: bool
    workspace_access: str
    with_data: bool
    with_mcp: tuple[str, ...]
    retry_policy: ModelRetryPolicy | None
    approve_tools: tuple[str, ...]
    variables: dict[str, str]
    global_variables: dict[str, str]
    foreach: str | None
    max_foreach_items: int = 1000
    json_inputs: dict[str, JsonInputSpec] | None = None
    json_operation: dict[str, Any] | None = None
    filesystem_operation: dict[str, Any] | None = None
    python_script: dict[str, Any] | None = None
    conversation_items: tuple[Any, ...] | str | None = None
    conversation_final_prompt_file: Path | None = None
    iteration_id: str | None = None
    excluded_paths: tuple[Path, ...] = ()
    response_format: str = "text"
    output_schema: dict[str, Any] | None = None
    output_schema_path: Path | None = None
    output_schema_enums: dict[str, str] | None = None
    # Explicit [steps.retry] keys, before load-time defaults are applied.
    retry_overrides: dict[str, int | float] | None = None
    when: dict[str, Any] | None = None
    json_restart_attempts: int = 0
    tool_policy: dict[str, Any] | None = None
    system_prompt: FlowSystemPrompt | None = None
    skills: tuple[str, ...] = ()
    skill_script: dict[str, Any] | None = None
    skill_context_inventory: dict[str, Any] | None = None
    output_validator: dict[str, Any] | None = None
    skill_resources: dict[str, tuple[str, ...]] = field(default_factory=dict)
    flow_root: Path | None = None
    ai_label: str | None = None
    ai_label_position: str | None = None


@dataclass(frozen=True)
class FlowDefinition:
    source: Path
    steps: tuple[FlowStep, ...]
    excluded_paths: tuple[Path, ...] = ()
    inputs: tuple[str, ...] = ()
    result: str | None = None
    result_fallback: str | None = None
    # Root-level [retry], separate from effective per-step defaults.
    retry_policy: ModelRetryPolicy | None = None
    checkpoint_snapshot_max_bytes: int = 200_000_000
    checkpoint_max_candidates: int = 20_000
    retain_intermediate: bool = True
    checkpoint_preserve_steps: tuple[str, ...] = ()
    max_foreach_items: int = 1000
    system_prompt: FlowSystemPrompt | None = None
    flow_root: Path | None = None
    invocation_input_file: Path | None = None
    workspace_root: Path | None = None
    input_defaults: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _FlowResultValue:
    text: str
    is_json: bool


@dataclass(frozen=True)
class _RunStartSnapshot:
    checkpoint_fingerprints: dict[tuple[str, str], bytes]
    checkpoint_paths: tuple[Path, ...]
    previous_output_fingerprints: dict[tuple[str, str], bytes | None]
    available_outputs: dict[str, str]
    output_json: dict[str, bool]


