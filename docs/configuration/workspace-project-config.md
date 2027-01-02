# Workspace project configuration

cli-agent automatically checks the selected workspace for
`<workspace>/.cli-agent/project.toml`. The file is optional. It supplements
the existing global `config.toml` (or an explicit `--config` file); it does
not replace it.

Configuration precedence, from lowest to highest:

1. Global `config.toml` (or an explicitly selected configuration).
2. Only the fields present in `.cli-agent/project.toml`.
3. Explicit launch arguments (such as `--model`).

Nested TOML tables merge **by key**. For example, if the project sets only
`[model].model`, the global `provider`, `base_url`, `timeout` and
credentials remain in effect. Arrays, including `[[mcp_servers]]`, are
replaced in full when explicitly supplied by the project. Existing validation
and machine-level administrator security policy still apply.

## Project-specific system prompt

The base agent role can be replaced for a workspace without changing the
technical MCP, Evidence, plan, delegation or security instructions.

```text
workspace/
  .cli-agent/
    project.toml
    system.md
    mcp-data-123/
      checkpoint.json
```

```toml
# workspace/.cli-agent/project.toml
[agent]
system_prompt = "system.md"

[model]
model = "project-model"
```

```text
# workspace/.cli-agent/system.md
You are an expert analyst of time-series and industrial automation.
Explain measurements, calculations and uncertainties separately.
```

The `system_prompt` value must be the name of a direct child file in the
workspace's `.cli-agent` directory. Nested, absolute, drive-qualified and
symlinked paths are rejected. Files must be nonempty UTF-8, at most 256 KiB.
An invalid or missing explicitly configured prompt is a startup error.
With no `system_prompt` setting, cli-agent uses its existing built-in
base prompt.

The configured base prompt is the common fallback for Main, delegated
sub-runs and Planning (which also receives its dedicated preparation instructions).
Knowledge-specific prompts remain unchanged.

### Optional Main/worker roles

```toml
[agent]
system_prompt = "system.md"
planning_enabled = true

[agent.main]
system_prompt = "orchestrator.md"
exclude_mcp = ["signaldeck_energy", "signaldeck_climate"]

[agent.sub_run]
system_prompt = "analyst.md"
exclude_mcp = []
tool_description = "Workers can retrieve energy and climate measurements and analyze time series."
```

All three prompt files follow the same private workspace-file rules above.
Main and sub-runs independently select their role-specific prompt if set,
otherwise the common base prompt (including existing Flow/SDK base-prompt
selection), otherwise the built-in default. Planning continues to use the
common base prompt, not either role override. The product-generated policy
and capability instructions remain in place. The custom worker description
is appended to the built-in delegation tool description; it does not replace
its technical contract or grant access.

By default both roles receive the same configured MCP servers as before
(subject to their existing intrinsic capability restrictions). Each exclusion
list removes exact MCP server names only from its own role, both from the
model's callable tools and from runtime authorization. A server excluded
from Main can still be available to workers. The lists do not enable servers,
override administrative approvals, bypass session disables or Flow tool
allowlists, or alter the separate Knowledge phase. Planning receives the
common project guidance and applicable reference context, including MCP
instructions, but no informational catalog of Main or worker tools. Main
receives no informational worker catalog either; use the delegation
description and role prompts to explain worker responsibilities.

These optional settings are also supported in the user configuration;
project overrides take precedence. With neither role configured, the existing
behavior is retained.

### Optional structured output modes

```toml
[agent.planning]
output_mode = "prompted"

[agent.knowledge]
output_mode = "tool"

[agent.sub_run]
output_mode = "native"
```

All three settings default to `tool` (the `final_result` output tool).
With `prompted`, the model receives the schema in the system prompt and
submits JSON text (the provider may also enable JSON object mode).
With `native`, the same typed schema is also sent as the provider's JSON
Schema response format. Native mode requires provider/model support; no
silent downgrade is performed if a mode is unsupported. Some providers
cannot combine native structured output with ordinary function tools.
For local models, compare `prompted` and `native` with `tool`.

These settings apply independently and use the normal project-over-user
precedence. They do not enable a phase or grant additional tools. The same
strict Pydantic contracts, output and provenance validators, retry budgets and
tool authorization apply in each mode. A mixed text-output/effect response
cannot complete the phase before the existing effect boundary has run.
Main and the isolated tool-free Evidence validator retain their current
output contracts. Injected chat-only SDK clients retain their legacy default
behavior; explicitly requested alternative modes require native model
requests. SDK-provided replacement or explicitly exported phase agents
retain their separately configured output types.

The SDK's managed workflow also accepts `planning_output_mode`,
`knowledge_output_mode` and `sub_run_output_mode` keyword overrides in
`AgentBuilder.with_project_config()`.

### Optional browser session system-prompt editor

```toml
# workspace/.cli-agent/project.toml
[ui]
allow_system_prompt_override = true
```

This opt-in defaults to false and is rejected in the global user config.
The embedded browser UI edits the effective Main base prompt. If Main has
its own configured prompt, this changes only Main; otherwise the editor
continues to change the common base prompt as before. Harness-generated
tool, context and policy instructions are not
editable through this control. The editor requires the current browser
session's authenticated tab lease; standalone API clients cannot use it.
The value must be nonempty UTF-8 text of at most 256 KiB.

Apply affects subsequent requests in the current live session; changes
during a run or pending approval/frontend handoff are rejected.
Reset history preserves the prompt; Reset to default restores the original
base prompt without clearing history. Every new or restored saved session
starts with the configured default. Overrides are not stored in configuration
files or saved as session configuration, and are lost at server restart.
Saved conversation history can still contain responses produced under the
old prompt. Use separate sessions for controlled comparisons.

The administrative security audit, when enabled, records a metadata-only
`system_prompt_override` event when a run uses an override. The event does
not include prompt text or a hash. Existing diagnostic logging and saved
conversation behavior are unchanged. Only enable editing for trusted UI
users; this intentionally allows them to change the agent's base instructions,
not its actual tool permissions.

## Logging and local debug trace

The project may not set `[logging].file`, `max_bytes` or `backup_count`.
These application-log storage and retention options belong exclusively to the
global or explicitly selected user configuration. Logs live under the state
directory's dedicated `logs/` subdirectory. Existing project overrides for
these fields must be removed (or moved to the global configuration).

`[logging].debug_trace = true` in project.toml requests content recording for this workspace. The project may also set it to false to override the global setting. It never grants the capability: the machine-wide `[logging].allow_debug_trace = true` is required. See [Debug Trace](../security/debug-trace.md).

## Optional agent capabilities

```toml
# workspace/.cli-agent/project.toml
[agent]
evidence_enabled = true
sub_runs_enabled = false
```

Both options default to `true`. They may also be set in the global config
and overridden by the project. Set `evidence_enabled = false` to disable
the built-in Evidence and plan tools, their generated system instructions,
source-reference annotation and evidence projection. Sub-runs require the
existing source-backed Evidence handoff, so disabling Evidence also disables
sub-runs, even if `sub_runs_enabled = true`. Set only
`sub_runs_enabled = false` to disable delegation and its generated instructions
while keeping Evidence and plan available. Disabled internal calls are rejected
at runtime, not merely omitted from the tool list. Existing MCP permissions
and Flow tool policies still apply. Custom system prompts and external MCP
instructions are not rewritten.

Configure the deterministic Evidence visibility policy (also available in the
user config; project values override individual keys):

```toml
[agent.evidence_compaction]
immediate_threshold_bytes = 5120
visible_result_budget_bytes = 32768
keep_recent_tool_results = 3
```

The budget prioritizes older lineage ancestors, then evidence-linked results.
Only recoverable sources are compacted, and recent source/recall returns stay
visible during budget-based compaction. A budget of zero disables the second
stage. See [Evidence capability](../knowledge/evidence-capability.md).

### Agent Skills

The project may restrict, but never expand, globally configured skills:

```toml
[skills]
enabled = false
# Alternatively, keep skills enabled and exclude specific names:
# disabled = ["pdf", "data-analysis"]
```

Projects may set `enabled = false`, add `disabled` and `disabled_tools` entries, and supply `config`, `context_files`, `context_collections`, `tools` and `script_execution` tables. Global and project exclusions are combined. `enabled = true` and new skill paths are rejected. See the [complete project configuration reference](project.md#skills). Disabled skills are unavailable even via explicit
activation. An explicit `--config` still replaces the global configuration;
the machine-wide administrator policy remains in effect. See
[Agent Skills](../skills.md) for the local instruction trust model.

### Workspace access and checkpoints

The prompt file and `project.toml` are read by the **host-side configuration
loader**, not by OS or Data MCP file tools. Files directly inside
`.cli-agent/` remain inaccessible through built-in workspace tools, including
when an `allowed_paths` grant happens to cover a parent folder.

The host may create its own session artifact subdirectory (e.g.
`.cli-agent/mcp-data-123/`). Managed Data tools can read only exact
host-registered artifacts there, even without OS access. This exception is
not a general read/write grant for `.cli-agent` or other session directories.
Explicit path exclusions still take precedence.

External MCP servers operate under their own capabilities and are not made
private by the built-in file-access rules. Use trusted projects and controlled
external tools when supplying project-level system instructions.

### Startup modes

The same workspace lookup is used by CLI interactive and one-shot sessions,
`cli-agent-api`, the embedded browser UI and Flow steps. In Flow steps,
the project file applies to the selected workspace; any step-specific
configuration is the base before the project override. CLI arguments continue
to win over both files.


### MCP tool timeout

```toml
[agent]
mcp_tool_timeout = 900
```

The default is 600 seconds. The value must be finite and strictly positive
(integer or float seconds). It applies to individual MCP tool invocations
in the main and Knowledge phases, including the complete additional Knowledge
tool call, the OKF root index, and direct SDK MCP calls. It does not change
the MCP initialization/list-tools timeouts, LLM request timeout, or any
external overall deadline. There is no separate total time budget for the
initial Knowledge run. SDK callers can also set
`with_project_config(mcp_tool_timeout=900)`.


### Adaptive preparation (optional)

```toml
[agent]
planning_enabled = true
max_planning_tool_calls = 10
max_additional_knowledge_calls = 5
```

When disabled (the default), the existing initial Knowledge invocation receives
 the complete user request, then the Main Agent runs as before. When enabled,
 a separate preparation model loop replaces that initial Knowledge invocation.
 It sees the original request, conversation, active skill context, reference
 contexts (including applicable MCP instructions) and existing findings. It does
 not receive an informational execution tool catalog. It may ask focused
 Knowledge questions using the existing reentry tool when configured.
 No skill activation, OS, arbitrary MCP, sandbox execution, sub-run, evidence
 or publication tools are available in preparation. Every attempted preparation
 tool call uses the preparation budget; zero disables Knowledge calls but not
 the final planning decision. The normal reentry limit is shared
 with Main; if at least two calls are configured, one is reserved for Main.
 Planning does not consume the separate main/sub-run tool budget. Calls honor
 existing allowlists, session flags and MCP deadlines. There is no new time budget.

The validated initial plan is installed in the existing evidence state when
 available and permitted, otherwise provided as a revisable context object.
 Original selected OKF concepts/Chroma chunks are deduplicated by source ID and
 content, registered individually as evidence context sources and handed off with
 per-question coverage and gap reports. Explicitly read skill resource content is
 handed off too. The planning model does not author evidence. If preparation
 fails, Main receives the successfully collected material and failure status;
 there is no fallback to sending the entire user task to Knowledge. External
 cancellation still propagates. Required Knowledge failures during preparation
 are reported as failed reentry calls (as in Main reentry); they are not facts
 about repository contents. When planning is enabled the planner decides whether
 Knowledge is needed, including for simple or unrelated requests.

SDK: `with_project_config(planning_enabled=True, max_planning_tool_calls=10)`.
The SDK reports model events with phase `planning` and Knowledge trace origin
 `planning`; the authenticated Web UI exposes the latest preparation model
 context separately. The removed context-dump feature is not available; use the separately administrator-authorized [debug trace](../security/debug-trace.md) if sensitive local tracing is needed.

The `[agent].max_additional_knowledge_calls` setting is also available in the
user `config.toml` and the workspace `.cli-agent/project.toml`. The project
overrides the user value under the normal configuration merge. It accepts a
nonnegative integer, default `5`. An explicit SDK run override takes precedence
over the loaded configuration; omitted or `None` uses its value. SDK configurations
remain explicitly selected (no implicit workspace overlay). Zero disables
additional Knowledge calls; with planning enabled it disables all Knowledge
retrievals, since the broad initial retrieval is replaced by the planner.
