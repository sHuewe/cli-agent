# Deterministic Flow execution

`flow.py` is the Flow CLI/orchestrator: steps, foreach, variables, checkpoint/resume, model overrides and retry policies. `flow_json_operations.py`, `flow_json_validation.py` and `flow_json_grouping.py` implement deterministic data transforms. `flow_filesystem_operations.py` implements bounded read-only inventories; `flow_filesystem_windows.py` provides the Windows backend.

Keep checkpoint, overwrite, and retry semantics stable. Validate workspace paths before any traversal and preserve POSIX no-follow / Windows reparse safety. The console script uses `cli_agent.workflows.flow:main`.

`flow_models.py` contains immutable value objects (`FlowStep`, `FlowDefinition`, `JsonInputSpec`, `_FlowResultValue`, `_RunStartSnapshot`). Mutable execution budgets and the runtime context stay alongside the runner, because they must share its dynamically enforced safety limits.

The root TOML configuration checks are grouped in `_parse_flow_root()`; `load_flow()` still owns validated step parsing. The runner retains mutable execution state, checkpoint/foreach ordering, path claims, and run-start snapshots. `_execute_filesystem_step()` and `_execute_json_step()` own deterministic operation execution and JSON result persistence; `_execute_model_iteration()` handles one model or conversation iteration including its live mutation-protection snapshot. `_preflight_subflow_batch()` checks every concrete child invocation and sibling collision before the first child executes. `_preflight_foreach_output_batch()` validates all foreach output paths, ownership collisions, and run-start checkpoints before any iteration executes.  `_execute_subflow_iteration()` recalculates sibling protection for each recursive invocation and only returns a verified child result. `_prepare_iteration_checkpoint()` performs the per-iteration claim/checkpoint preparation, while `_resolve_iteration_previous_output()` uses only run-start snapshots. These helpers are called at the original execution boundaries so checkpoint/overwrite timing and security limits remain unchanged.

## Custom base system prompts

A flow and each model or subflow invocation step can specify a static,
workspace-relative UTF-8 system prompt file (maximum 256 KiB):

```toml
version = 1
system_prompt_file = "prompts/system.md"
system_prompt_mode = "append"

[[steps]]
id = "extract"
prompt_file = "prompts/extract.md"

[[steps]]
id = "verify"
prompt_file = "prompts/verify.md"
system_prompt_file = "prompts/system-verify.md"
system_prompt_mode = "append"
```

The default mode when a file is supplied is `replace`. With no file, inherit.
Resolution starts at the configured project (or built-in) base prompt,
then applies the parent flow, calling subflow step, child flow and actual
model step in order. Append adds text separated by two newlines; replace
discards only earlier **base** text. Every model turn of a conversation
uses the same effective base. Runtime time, MCP, workspace, evidence,
sub-run and JSON/schema instructions and technical permission checks are
unchanged. Deterministic steps cannot specify model prompt overrides.

Files must be nonempty regular UTF-8 files within the workspace, with no
symlink, junction, hardlink or sensitive-file path. They are read when the
flow definition is loaded and reserved against flow outputs and agent
mutations. Prompt text is literal (no variable expansion). These files
are ordinary workspace files, not private secret storage. Existing
project prompt configuration in .cli-agent/project.toml is unchanged.
The combined custom base is bounded to 256 KiB.

Checkpoint behavior is unchanged: modifying a system prompt does not
invalidate existing outputs. Explicitly remove the relevant checkpoints
or use the existing overwrite settings to rerun affected steps.
