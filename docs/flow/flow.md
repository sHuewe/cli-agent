# Multi-step flows

`cli-agent-flow` orchestrates multiple runs of `cli-agent` using the same reusable one-shot execution core. It does **not** introduce new agent capabilities or launch a separate `cli-agent` subprocess for each step. Each step or outer `foreach` iteration creates a fresh agent instance; optional conversation turns within that unit deliberately reuse the same instance.

The detailed original German guide is preserved as [flow.de.md](flow.de.md), including extended examples and implementation constraints.

## Related contracts

The Flow Runner is a declarative application interface to the shared runtime,
not an independent agent security boundary. The following guides describe
its more specialized capabilities and limits:

- [Step-local tool and exact-path policy](flow-step-tool-policy.md)
- [Trusted Python subprocess steps](flow-python-script.md)
- [JSON relations](flow-json-relations.md) and [global variables](flow-global-vars.md)
- [Semantic output validation](flow-output-validator.md)
- [Data flows and checkpoint persistence](../architecture/data-flow.md#dfd-2--flow-execution)

## Goals and execution model

- Sequential steps with independent ordinary agent configuration, model, prompts and contexts.
- Explicit per-step workspace access: `none`, `read` or `write`.
- Static variable forwarding; dynamic `foreach` over strictly parsed JSON output or declared flow inputs.
- Strict bounds on steps, iterations, nested flow depth and processing budgets.
- No shell steps and no dynamic selection of workspace, configuration, prompt, context or capabilities from model output.

```powershell
cli-agent-flow validate flow.toml --workspace C:\dev\project
cli-agent-flow run flow.toml --workspace C:\dev\project
```

The caller may explicitly select a separate `--flow-root`; the default is the workspace, preserving existing path semantics. The flow TOML, subflows, prompts (including system and conversation final prompts), JSON Schemas and trusted Python scripts/validators resolve against this single fixed **flow root**, not the individual TOML directory. All context and project-data paths, outputs, ordinary and compact checkpoints, and debug traces remain in the fixed **workspace**. Relative `config` paths continue to resolve from the directory of the declaring flow TOML and may be outside the workspace, as with `cli-agent --config`. Relative interpreter paths resolve against the fixed Flow Root (the workspace when no separate root is selected). An explicitly selected interpreter for a separate root must not be in or reached through the data workspace. No child flow may change either root.

Missing parent directories for outputs are created recursively during execution, including dynamic `foreach` outputs, but not during validation. Traversal using `..` is prohibited for resource and data paths; an absolute path must remain in its respective fixed root (Flow Root for orchestration resources, workspace for project data). Symlink/reparse-point escapes are rejected. The existing explicit config and interpreter exceptions remain.

Example with the default Flow Root (workspace):

```text
workspace/
├── manual.txt
├── instructions.txt
├── flow/
│   ├── flow.toml
│   ├── config.toml
│   └── prompts/create-okf.md
└── okf/
```

In `flow/flow.toml`, `config = "config.toml"` means `workspace/flow/config.toml`, while `prompt_file = "flow/prompts/create-okf.md"`, context paths `manual.txt` and `instructions.txt`, and `output = "okf/Index.md"` are workspace-root relative.

## Flow format

```toml
version = 1
config = "config.toml"
model = "qwen3.5:9b"

[retry]
max_attempts = 3
initial_delay_seconds = 1
backoff_multiplier = 2
max_delay_seconds = 10

[[steps]]
id = "discover"
prompt_file = "prompts/discover.md"
add_file_context = ["manual.txt", "architecture.md"]
add_web_context = ["https://docs.example/reference"]
output = "work/items.json"
overwrite_output = true
workspace_access = "read"
with_data = true
with_mcp = ["code-validator"]

[[steps]]
id = "process"
config = "config-process.toml"
model = "larger-model"
prompt_file = "prompts/process.md"
foreach = "steps.discover.output.items"
output = "result/${item.id}.md"
overwrite_output = true
workspace_access = "write"
approve_tools = ["os__write_file", "os__make_directory"]

[steps.vars]
id = "${item.id}"
title = "${item.title}"
```

The workspace is fixed for the complete flow. Every step may select its own normal agent configuration and model. `approve_tools` contains exact exposed tool names, such as `os__write_file`. Approval applies to calls from **that step's iterations only**; other tools still require normal approval (or fail without interactive input). This never activates missing capabilities or bypasses administrative, workspace or network policy.

## Configurable foreach iteration capacity

The default limit is **1,000 items per foreach step**. Large, independently
checkpointed processing pipelines may opt into a higher capacity using a
top-level table in their Flow TOML:

```toml
version = 1

[limits]
max_foreach_items = 5000

[[steps]]
id = "process"
foreach = "input.items"
prompt_file = "prompts/process.md"
```

The validated range is **1–10,000**, and omission retains the previous
1,000-item default. The setting applies only to the ordinary `foreach`
source item count of this flow, including during checkpoint/preflight
evaluation. Subflows have their own independently declared setting.
This is a workload capacity limit, **not** a timeout, concurrency
setting or a reason to put larger content in one model call. Other
safety limits (output size, checkpoint budgets and conversation-item
limits) remain unchanged.

## Subflows and explicit interfaces

A step may invoke a statically declared child flow:

```toml
[[steps]]
id = "process"
flow = "flows/process-item.toml"
foreach = "steps.discover.output.items"
iteration_id = "${item.id}"

[steps.input]
item = "${item}"
```

The child defines an explicit public interface, for example:

```toml
version = 1
inputs = ["item"]
result = "steps.review.output"

[[steps]]
id = "analyse"
prompt_file = "prompts/analyse.md"
[steps.vars]
id = "${input.item.id}"

[[steps]]
id = "review"
prompt_file = "prompts/review.md"
response_format = "json"
[steps.vars]
analysis = "${steps.analyse.output}"
```

The parent sees the declared child `result` as `steps.process.output`; it cannot inspect internal child steps implicitly. `foreach` retains the standard `iterations` aggregate and preserves child JSON results as structured values.

**Inputs are never inherited.** Parent variables and step outputs also do not automatically appear in child flows. Data enter only through `[steps.input]` and are available as `${input.<name>}`. Passed names must exactly match the child's `inputs = [...]`. Root invocations can supply those same declared names via `--input-file` (workspace-relative TOML/JSON object) and repeatable `--input NAME=VALUE` (literal strings) or `--input-json NAME=JSON` (typed JSON values), or via `run_flow(..., flow_input={...})`. Optional `[input_defaults]` supplies literal defaults for root invocations only. Missing required or unknown input names fail; children still receive all declared inputs through explicit `[steps.input]` mappings. A top-level flow needs no `result`, but every child flow does. `result` is a reference such as `steps.review.output` or `steps.review.output.result`, not an extra step.

Parent and child run in the same process with the same fixed workspace and flow root. Parent `exclude_paths` remain restrictive through children. All statically referenced flow, prompt, context and workspace-local configuration files become protected inputs. Subflow paths cannot be derived from LLM output, iteration items or child inputs. Recursive validation rejects cycles and enforces maximum depth. There is no global runtime limit on the number of step iterations across the flow tree; per-`foreach` limits and other resource bounds still apply.

Child JSON checkpoints obey the normal rules. A subflow step does **not** create an extra parent checkpoint; make child steps individually resumable with `response_format="json"` and unique output paths. Child output paths may use explicit input variables, with resolved paths checked against the workspace and protected flow inputs.

For dynamic nested `foreach`, the runner inventories matching declared JSON output patterns at **the start of the entire run**, with limits on file count and aggregate size. Only unchanged files existing at startup may be reused as checkpoints. Files created later in the same run cannot become checkpoints, even if their paths are recognized subsequently. If child inputs can be reconstructed at startup (for example from a prior JSON checkpoint), child invocations and checkpoints can also be captured. Invocations first discovered from fresh model output run normally without retroactive checkpoint recognition.

## Foreach, variables and prior outputs

`foreach` can iterate a list from a previous output, e.g. `steps.discover.output.items`, or directly from a declared flow input using `input.<path>`. Input fields must be declared, and the evaluated value must be a list. Limits on element counts, IDs and output paths always apply.

Variables can reference previous steps via `${steps.<id>.output[.<path>]}`:

```toml
[[steps]]
id = "plan"
prompt_file = "prompts/plan.md"
response_format = "json"

[[steps]]
id = "implement"
prompt_file = "prompts/implement.md"
[steps.vars]
summary = "${steps.plan.output.summary}"
details = "${steps.plan.output.details}"
complete = "${steps.plan.output}"
```

Field access strictly parses the referenced output as JSON. Nested paths are supported; objects/lists are serialized as compact JSON. A reference to the complete output forwards it unchanged, including plain text. Only **earlier** steps may be referenced; self and forward references fail while loading. Aggregate `iterations` output is also available.

Root `[vars]` are static string variables; `[steps.vars]` overrides them. See [global flow variables](flow-global-vars.md).

## Deterministic Markdown section splitting

`filesystem_operation.kind="markdown_sections"` extracts contiguous line ranges from a Markdown file without calling a model:

```toml
[[steps]]
id = "sections"
output = "state/sections.json"
overwrite_output = false
[steps.filesystem_operation]
kind = "markdown_sections"
source_path = "${input.source.path}"
target_chars = 30000
max_sections = 32
```

Files up to `target_chars` yield `mode="direct"` and `sections=[]`. Larger files yield `mode="sections"`, with each section containing `id`, `start_line`, `end_line` and `title`. Ranges are contiguous and gap-free and preferentially split at Markdown headings. No LLM chooses the ranges. A downstream `foreach` over `steps.sections.output.sections` therefore skips short documents.

Only workspace-relative, regular, non-symlink `.md`/`.markdown` sources are accepted; limits are **8 MB**, **200,000 lines**, and `max_sections` sections. Violations fail explicitly. Outputs contain line ranges/headings, never original text passages. `target_chars` refers to characters, not model tokens.

## Declared JSON inputs

A model step can have the orchestrator load JSON output artifacts from earlier completed steps (including nested subflows) without granting OS read capability:

```toml
[[steps]]
id = "route"
prompt_file = "prompts/route.md"
response_format = "json"
workspace_access = "none"

[steps.json_inputs.scan]
path = "state/chunks/scan-${input.chunk.document_id}-${input.chunk.id}.json"
```

The prompt can use `{{var:scan}}` to include the JSON. Templates allow input/item/iteration references. Collections can be declared:

```toml
[steps.json_inputs.routes]
iterate = "input.scans[].output.chunks[]"
path = "state/routes/${each.document_id}-${each.id}-${input.folder.id}.json"
```

`iterate` walks lists rooted under `input` or `item`; nested `[]` flatten multiple levels. The path is resolved once per element using `${each.field}`; `{{var:routes}}` is a JSON array, and empty collections yield `[]`.

**Security:** Every declared `json_inputs.path` must point to a previously completed step's **declared JSON output file**. The privilege is run-scoped, never granted by arbitrary filenames, file context or model tool calls. The runner checks workspace containment, file identity, JSON validity and fingerprints; replaced/unproduced artifacts are rejected. `exclude_paths` continues to restrict the model's OS MCP, not the orchestrator's explicitly declared read.

JSON inputs are loaded **only after checkpoint selection**, and only for steps actually executed. Reusable checkpoints skip those reads. Inputs may be produced by an earlier step in the same run. Limits: at most **1,000 JSON files and 100 MB UTF-8 raw input per model call**; individual structured JSON and `foreach` aggregates may also reach 100 MB. Run-start snapshots have their own limits. These are safety ceilings, not promises about LLM context size. This is not a general file reader and performs no shell/OS tool operations.

## Multiple conversation turns per step

A step may run sequential user prompts in **one agent session** using `conversation_items`, independently of outer `foreach`:

```toml
[[steps]]
id = "update_links"
prompt_file = "prompts/update-links.md"
conversation_items = ["operations", "application", "rules"]
response_format = "json"
[steps.vars]
directory = "${conversation.item}"
```

The same rendered prompt runs three times. Across `agent.ask()` calls, the session retains user prompts and final assistant responses in conversation history, **not** all previous tool calls/results. This supports larger tasks without carrying all former raw tool outputs into later contexts.

Conversation items can originate from a static list, a previous step's list, or the current outer `foreach` item, with an optional final prompt. The last response is used as the step result when no separate final prompt is configured. The required response format is enforced for each turn, not just at the end. Follow the full examples in [the original detailed flow guide](flow.de.md) when configuring advanced conversation items.

## Reusable flow definitions

```shell
cli-agent-flow validate flows/main.toml --flow-root /shared/cli-agent-utils --workspace /projects/a --input-file flow-inputs.toml
cli-agent-flow run flows/main.toml --flow-root /shared/cli-agent-utils --workspace /projects/a --input-file flow-inputs.toml --input language=en
```

```toml
# flow-inputs.toml (in the workspace)
source_dir = "src"
knowledge_dir = "knowledge"
language = "de"
```

Declare `inputs = ["source_dir", "knowledge_dir", "language"]` in the flow; use `${input.knowledge_dir}` in permitted output templates and `[steps.vars]` for prompt variables. JSON/TOML input files and `--input-json` preserve JSON-compatible scalar, array and object types; `--input` always produces strings. Root precedence is defaults, then input file, then CLI overrides (a name may occur only once across both CLI flags). SDK inputs override defaults. Defaults apply to direct root invocations only; subflow calls still require explicit mappings for every declared input. Input files are explicit, bounded and protected against runner/agent mutation. Do not store credentials in flow inputs or CLI arguments. `validate` checks the concrete root invocation as far as its inputs and startup checkpoints permit; outputs depending on fresh model results are checked later. The SDK supports `load_flow(..., workspace=..., flow_root=...)`, `validate_flow(..., workspace=..., flow_input=...)`, and `await run_flow(..., workspace=..., flow_input=...)`.

For example, define reusable defaults in the root flow:

```toml
inputs = ["source_dir", "knowledge_dir", "language", "max_items"]

[input_defaults]
source_dir = "src"
knowledge_dir = "knowledge"
language = "en"
max_items = 100
```

```shell
cli-agent-flow run flows/main.toml --flow-root /shared/cli-agent-utils --workspace /projects/a --input language=de --input-json max_items=50
```

Defaults must be JSON-compatible literals; unknown keys and missing required inputs are errors. For concrete SDK validation using only defaults, pass `flow_input={}`; omission retains structural SDK validation.

The flow root is trusted local orchestration, not a second OS MCP workspace. Paths are static, bounded by the chosen root and reject traversal, symlinks/reparse points and hardlinked resource files. The project workspace remains the general built-in OS MCP file-access boundary; selecting a Flow Root does not expand it. If roots overlap, declared resources inside the workspace retain their existing mutation protections. Trusted Python subprocesses retain their separate host execution boundary and run with workspace as cwd; they are not sandboxed by this feature.

## JSON checkpoints and resume

A step with `response_format="json"`, an `output`, and `overwrite_output=false` may reuse a valid existing output as a checkpoint. Only files present **at flow run startup**, recognized and validated before model execution, qualify. A file appearing later in the same run from an earlier step, tool or external process is never retrospectively accepted.

Ordinary JSON checkpoint semantics are unchanged for external roots and root inputs. The runner does not infer freshness across separate runs from changed inputs, flow definitions, or source data. Use distinct output paths, content-addressed task keys, or `overwrite_output=true` when inputs should invalidate an ordinary checkpoint. Compact completion identities include the external flow root and effective root invocation inputs. Checkpoints are intentionally editable working data; operators may manually correct or improve results before resuming. They are not authenticated proof of historical execution. Use trusted workspace state for decisions that rely on historical provenance. Concurrent runs writing the same workspace remain unsupported.

Checkpoint reads use ordinary workspace/file safety checks and strict JSON parsing. For valid start-snapshot checkpoints the agent is not started for that step/iteration; the loaded JSON text becomes its output. Invalid JSON checkpoints fail instead of being silently overwritten. For text response steps, existing output with `overwrite_output=false` remains an error.

`overwrite_output=true` disables checkpoint reuse and always runs the step. For JSON outputs, it may intentionally load the **run-start state of its own output** as a prompt variable for updating/replacing that file. The runner never treats files created or changed after run startup as old state.

### Load and update a previous JSON output

A step can load the JSON content of its own output file as **initial state**, run the agent again, and write an updated result to the same file. This requires `response_format = "json"`, a declared `output`, and `overwrite_output = true`. The initial state is available in prompt variables as `${previous_output}`, including nested field access such as `${previous_output.count}`:

```toml
[[steps]]
id = "update_state"
prompt_file = "prompts/update-state.md"
response_format = "json"
output = "state/result.json"
overwrite_output = true

[steps.vars]
previous = "${previous_output}"
count = "${previous_output.count}"
```

The full `${previous_output}` value is serialized as JSON. Nested object fields are accessed like `${item...}`. If the output file did **not** exist at flow run startup, the full `${previous_output}` expression evaluates to JSON `null`; accessing a field such as `${previous_output.count}` without existing state is an error.

Initial state is frozen by the **run-start snapshot**. Files created or modified later in the same run are never silently adopted as previous output. Existing files are integrity-checked before their state is used. For `conversation_items`, every turn within the same outer iteration sees the same initial `previous_output`; only the final assistant reply becomes the new output.

For `foreach`, `previous_output` is determined **per iteration's output file**, so each iteration can update its own stored state. The iteration set must be derivable from checkpoints already present at run startup. If the `foreach` source only becomes known through model execution during the current run, the flow fails rather than treating a subsequently discovered file as initial state.

Unlike resume mode, `overwrite_output = false` treats valid existing JSON as a checkpoint and skips model execution; with `overwrite_output = true`, an existing JSON file provides initial state while the step still executes. Missing previous state is permitted with the full `${previous_output}` expression, allowing initialization with `null`.

### Stable foreach iteration IDs

Stable IDs may be configured via `iteration_id`, derived from each item. They ensure deterministic output filenames and checkpoint ownership across repetitions. The runner checks uniqueness, path safety and output claims before execution. Details and edge conditions remain in [flow.de.md](flow.de.md).

## Small example and debug traces

A complete introductory example is at [examples/flow-basic](../../examples/flow-basic/README.md). From that directory, run `cli-agent-flow validate flow.toml` followed by `cli-agent-flow run flow.toml`; the current directory becomes the workspace.

Enable `[logging].debug_trace=true` in config.toml or project.toml with administrative `[logging].allow_debug_trace=true` to record one private JSONL trace per executed agent/step under `.cli-agent/traces/`. The trace records the logical step/foreach correlation label. See [Debug Trace](../security/debug-trace.md).

## Security model

Flow TOML is user-controlled orchestration configuration. Model output is untrusted data.

- No step may override the workspace.
- Security/capability fields (`config`, `model`, `prompt_file`, `add_file_context`, `add_web_context`, `workspace_access`, `with_mcp`, `retry`, `approve_tools`) are **never** interpolated from `foreach` data.
- Model-generated values may parameterize prompt variables and output filenames only. Resulting paths are checked again for traversal, absolute escapes and symlinks/reparse points.
- No generic shell/command step exists; the same one-shot execution core is called directly.
- Network, MCP and credential restrictions remain enforced by core and admin policy.
- Every step/outer iteration gets a fresh agent, so session approval and history do not implicitly transfer.

The initial version allows at most **100 flow steps** and **1,000 items per `foreach`**.

## Conditional steps (`when`)

Model, deterministic JSON-operation and subflow steps support a declarative `when` condition:

```toml
when = { ref = "steps.assess.output.action", eq = "split" }
```

Allowed references are earlier `steps.<id>.output[.<field>]`, earlier `steps.<id>.status` (values `completed`, `skipped`), `input.<field>`, and `item[.<field>]`/`iteration.id` when inside `foreach`. Operators: `eq`, `neq`, `in` (nonempty list of scalar values), `exists` (boolean). Groups may nest with `all` and `any`. Skipping a step does not mean it provides a synthetic result. Branching based on different checkpoint/data states requires consistent checkpoint inputs and does not implement a `result_first` choice among alternative branches.

## Deterministic checkpoint inspection

`filesystem_operation.kind="checkpoint_status"` validates older verification checkpoint candidates without model calls. It requires `overwrite_output=true` to generate a fresh result each run.

```toml
[[steps]]
id = "resume"
output = "state/resume.json"
overwrite_output = true
[steps.filesystem_operation]
kind = "checkpoint_status"
paths = ["${input.state_dir}/verify-v2-${input.checkpoint_key}.json", "${input.state_dir}/verify-v3-${input.checkpoint_key}.json"]
expected_status = "ok"
expected_source_path = "${input.concept_path}"
```

Result fields: `completed`, `checkpoint`, `source_path`. Missing, invalid or nonmatching JSON checkpoints are ignored; a successful match also requires the referenced source to exist as a regular file. This check **does not prove its contents are unchanged**; callers may need extra content/fingerprint verification.

## Deterministic directory inventory

```toml
[[steps]]
id = "inventory"
output = "state/inventory.json"
overwrite_output = true
[steps.filesystem_operation]
kind = "inventory"
directory = "${input.directory}"
recursive = false
extensions = [".md"]
exclude_names = ["index.md", "log.md"]
max_entries = 10000
```

Returns JSON with `directory`, `files` (`name`, `path`, `size_bytes`), `directories` (`name`, `path`), `file_count`, `directory_count`. Paths are sorted and workspace-relative. No file content is read. Traversal through `..`, symlinks and reparse points is rejected; `max_entries` counts every examined entry, even filtered entries. POSIX/Windows traversal uses OS-specific safe file operations. This is independent of OKF and can feed a `foreach` list. Use `overwrite_output=true` for current inventories; `false` may reuse a run-start checkpoint.

## Deterministic JSON operations without a model

Steps with `[steps.json_operation]` transform prior completed flow JSON artifacts without LLM, MCP tools or OS access. Sources must be declared under `[steps.json_inputs.<name>]`; origin and file fingerprint are checked. Output conflict/checkpoint rules remain the same as for model steps. See the detailed guide and dedicated deterministic operation tests.

## Constraints and diagnostics

The engine currently executes sequentially; it has no parallel execution, no branch-result selector such as `result_first`, no general JSON Schema validator (foreach requires syntactically valid JSON and an expected list), and no flow-wide tool preapprovals.

On failure, `cli-agent-flow` reports exception type, last phase, flow path, step, optional foreach iteration ID and output. `OSError` additionally exposes `filename`, `errno` and Windows `winerror`. It does not dump prompts or JSON contents. For a Python traceback:

```sh
cli-agent-flow run flow/okf/flow_okf_from_doctrine/flow.toml --workspace . --debug
```

Debug tracebacks may contain internal paths and diagnostics; inspect before sharing. Diagnostics do not modify outputs or checkpoint resume semantics.


## JSON Schema contracts for model steps

A model step with `response_format = "json"` may optionally declare a
workspace-local JSON Schema file. The schema is loaded and checked when the
flow is loaded. It must be a Draft 2020-12 JSON Schema with a JSON object at
the root. Only local `$ref` pointers are allowed; external references and
dynamic references are rejected. Schema files are limited to 64 KiB.

```toml
[[steps]]
id = "extract"
prompt_file = "extract.md"
response_format = "json"
output_schema = "schemas/extract.schema.json"
output = "results/extract.json"
json_restart_attempts = 1
```

Example `schemas/extract.schema.json`:

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["title", "score"],
  "properties": {
    "title": {"type": "string", "minLength": 1},
    "score": {"type": "number", "minimum": 0, "maximum": 1}
  }
}
```

The schema is provided as a formatting requirement in the model system
prompt and checked by the native Pydantic AI output validator against the
final JSON text. Invalid answers use the existing five-attempt in-phase
format correction budget; optional `json_restart_attempts` then
starts a fresh attempt if correction is exhausted. Schema validation takes
place before writing the output file, preventing invalid model responses
from becoming checkpoints. The same rule applies to each iteration of a
`foreach` or conversation step.

### Dynamic enum values from earlier steps

Use `[steps.output_schema_enums]` on a JSON model step to bind the
`enum` of a **schema object** to a list produced earlier in the flow.
Keys are JSON Pointers **within the loaded JSON Schema**, not output
property names. Sources are `steps.<id>.output.<field>`,
`input.<field>` (declared child-flow inputs) or
`item.<field>` (inside `foreach`). A source must resolve to a
nonempty JSON array of scalar values; it cannot refer to the current
step or any later step.

```toml
[[steps]]
id = "discover"
prompt_file = "prompts/discover.md"
response_format = "json"
output = "state/discover.json"

[[steps]]
id = "classify"
prompt_file = "prompts/classify.md"
response_format = "json"
output_schema = "schemas/classify.json"
output = "state/classify.json"

[steps.output_schema_enums]
"/properties/category" = "steps.discover.output.categories"
```

Here, `discover` returns for example
`{"categories":["risk","opportunity"]}`; the `classify` schema
defines `properties.category` as a string without a fixed `enum`.
Immediately before that iteration runs, the allowed values are
inserted as `enum: ["risk", "opportunity"]`. The effective schema
is provided to the LLM and used to validate its answer. Reusable
JSON checkpoints are also checked against that iteration's effective
allowed values, not merely the static schema file.

The schema file is protected from modification. Bindings are
restricted to 32 enum fields, 1,000 scalar values each and 64 KiB
per bound list. Missing/invalid sources fail the step rather than
silently weakening the contract. Dynamic bindings never grant
filesystem, network or MCP permissions. They work independently
for each `foreach` item.

A schema validates the structure, not the factual correctness of an answer.
Schema files are trusted local configuration, not permission grants. Workspace
and MCP security policies remain unchanged.

### Regenerating schema-invalid checkpoints

Run `cli-agent-flow run flow.toml --delete-invalid-checkpoints` (alias: `--delete-invalide-checkpoints`) to delete and regenerate existing JSON step checkpoints that fail the current effective `output_schema`. Valid checkpoints are reused, including individual foreach iterations. Skipped steps are not modified. The option does not delete unreadable or malformed JSON, unrelated files, or compact completion markers, and does not change the normal overwrite policy or invalidate otherwise schema-valid downstream outputs. Without the flag, a schema mismatch remains an error.

## Step-local Agent Skills

An LLM step can select trusted, globally configured [Agent Skills](../skills.md):

```toml
[[steps]]
id = "review"
prompt_file = "review.md"
skills = ["development", "review"]
```

No skills are activated or advertised unless the step explicitly declares them.
Automatic activation is disabled for Flow runs. The same selection applies to
all iterations and conversation turns of that step, but is not inherited by
other steps or nested flows. Missing or disabled skills fail before the model
call. Deterministic steps and subflow invocation steps cannot declare skills.
The selected skills receive their effective user/project `skills.config`
values and `skills.context_files` snapshots when the step's agent activates them.
The administrator must separately authorize sandbox runtimes. Network-enabled
skills can execute installed scripts but not generated code; the independent
general interpreter is never offered to Flow steps. With an explicit tool
policy, allow `agent__read_skill_resource`, `skill__<skill>__execute_script`,
exact typed binding names and/or `agent__execute_code` as needed. Offline
execution does not require interactive approval or `approve_tools`; online
script tools require exact-name approval as well as administrative
authorization. The allowlist still applies. Migrate old shared script-tool
names in allowlists to the exact per-skill names.
See [Sandbox](../security/sandbox.md#tool-availability-and-approval).
Existing checkpoint reuse is unchanged; remove stale checkpoints explicitly
when changing skill instructions, selection, configuration or context files.


## Native skill inventory and script steps

Deterministic steps can explicitly select a configured installed skill without
creating an LLM agent. A fresh metadata-only inventory of an authorized
context collection supplies the foreach list:

```toml
[[steps]]
id = "inventory"
output = "results/inventory.json"
overwrite_output = true
[steps.skill_context_inventory]
skill = "table-tennis"
collection = "histories"
shared_context_files = ["current_ratings"]

[[steps]]
id = "analyze"
foreach = "steps.inventory.output.items"
iteration_id = "${item.id}"
output = "results/${item.id}-${item.fingerprint}.json"
[steps.skill_script]
skill = "table-tennis"
script = "scripts/tt.py"
args = ["--output", "/output/result.json", "player-analysis", "--matches-file", "/work/input/matches.csv", "--player-id=${item.stem}", "--ratings-file", "/work/input/ratings.csv"]
result_file = "result.json"
[[steps.skill_script.inputs]]
name = "matches.csv"
context_file = "${item.name}"
[[steps.skill_script.inputs]]
name = "ratings.csv"
context_file = "current_ratings"
```

The inventory's items have id (stable opaque ID), name (registered resource
label), filename, stem, size_bytes, sha256 and fingerprint. The fingerprint
includes the resource bytes, declared shared resource bytes, installed
skill tree, effective approved runtime and static native script declarations
in that flow. Use it in output paths for content-addressed resume. The
existing checkpoint engine reuses unchanged startup checkpoints; modified
input creates a new path. Old checkpoints are not removed automatically.
For arbitrary scripts with dynamic dependencies not represented by these
fingerprints use overwrite_output=true or an explicit versioned output path.
Downstream aggregations/reports should overwrite so they never reuse a stale
team result. Inventory steps require overwrite_output=true and cannot foreach.

Skill/script/input names and runtime selection are static; only installed
scripts under scripts/ are permitted. Argument substitution is restricted
to attached --option=${item.field} (or input/iteration) values, never a dynamic
command or argument list. Inputs permit exactly one context_file (registered
label, optionally rendered), text (static or explicit prior output/input
template), or json_input (name of a verified declared json_inputs entry).
No arbitrary host workspace imports. The admin must authorize the runtime;
native steps are offline by default. network=true is only permitted for an
administrator-network-enabled skill, never grants network by itself.
The selected skill and context snapshot are shared within the current Flow
run for the same config/skill; no raw files are given to the model automatically.
A result is one UTF-8 JSON value on stdout or the exact declared result_file
from /output. The runner validates JSON and optional output_schema before
writing the checkpoint. Nonzero exit/missing or malformed result fails the step.
Neither kind can be combined with LLM, MCP, Python subprocess or subflow steps.

## Semantic output validation

JSON model steps can use optional trusted [Python output validators](flow-output-validator.md) to reject and correct answers before writing checkpoints and to revalidate checkpoints on resume.

### Preload installed skill references on model steps

Use `[steps.skill_resources]` to select static reference paths per active skill,
independently of the tool allowlist. For example, with `skills = ["development"]`,
set `development = ["references/guidelines.md"]` in that table. The selected
reference text is available before the first model call, including with
`allowed_tools = []`. See [Skill resource preloading](../skills.md#explicit-resource-preloading).
This is only supported by LLM steps and does not change checkpoint reuse.

### Text output from native skill scripts

Native `skill_script` steps default to JSON. Set `response_format = "text"`
explicitly on a script step to persist its UTF-8 stdout or declared
`result_file` as text (for example Markdown), without JSON parsing. The
normal workspace output controls and sandbox policy still apply. Text
outputs cannot use JSON output schemas or be consumed as JSON inputs;
pass them as explicit `text = "${steps.report.output}"` script inputs.
Skill inventory and host Python steps remain JSON-only. Set
`overwrite_output = true` for refreshed downstream reports.

## AI output labels

Model/conversation steps with an explicit `output` may set `ai_label = "none"`, `"sidecar"` or `"inline"`. JSON contracts and internal Flow answers remain unchanged; `inline` also adds a visible label to MD/TXT text files. `ai_label_position = "end"` (default) or `"start"` controls placement; the administrative minimum defaults to `inline`. Checkpoint reuse preserves existing provenance. See [AI output labeling](../security/output-labels.md) for precedence, sidecar ownership, compact retention and limitations.
