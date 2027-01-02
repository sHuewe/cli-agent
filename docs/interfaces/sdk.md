# Python SDK (experimental)

[Interfaces](README.md) · [Documentation](../README.md)

Embed the runtime in a trusted Python host. The SDK has a separate host-application trust model: do not assume that application code is constrained in the same way as managed CLI/API/Flow entry points. Use the documented builder, session, phase and tool APIs rather than internal implementation details.

- [Pydantic AI integration](../architecture/pydantic-ai-integration.md)
- [Trust contracts](../architecture/pydantic-ai-trust-contracts.md)
- [Agent API](api/README.md)
- [Configuration reference](../configuration/README.md)

The SDK embeds the runtime in a trusted host application; programmatic policy,
callbacks and registered Python tools form part of that application's trust
boundary. For deployment review, see [data-flow.md](../architecture/data-flow.md) and
[security.md](../security/security.md).

The SDK is part of the regular `cli-agent` package, not a separate distribution.
The CLI programs `cli-agent`, `cli-agent-api`, and `cli-agent-flow` still
load the mandatory system-wide admin policy. SDK policy selection never changes
these programs.

## Jupyter / asynchronous applications

```python
from cli_agent.sdk import AgentBuilder

agent = (
    AgentBuilder()
    .with_admin_config(
        model_allowed_hosts=["localhost", "api.example.com"],
        mcp_allowed_hosts=["localhost"],
    )
    .with_project_config(
        workspace=".",
        model="qwen3.5:9b",
        provider="ollama",
        base_url="http://localhost:11434/v1",
        workspace_access="read",
        with_data=True,
    )
    .build()
)

await agent.start()
try:
    first = await agent.ask("Analyze the available data.")
    second = await agent.ask("Check your previous analysis.")
    print(second.answer)
finally:
    await agent.close()
```

`async with agent:` is also supported. `ask` returns an `AgentResult`
with an `answer` string. The session retains conversation history and evidence
between calls. MCP connections live on a single worker task even when notebook
cells submit their prompts in separate tasks.

## Configuration API: exact signatures and accepted options

The real Python method signatures in `cli_agent.sdk.builder.AgentBuilder` are:

```python
def with_admin_config(
    self, *, path: str | Path | None = None, **overrides: Any
) -> AgentBuilder: ...

def with_project_config(
    self, *, path: str | Path | None = None, **overrides: Any
) -> AgentBuilder: ...
```

Both accept keyword-only arguments. **The individual options below are
`**overrides` keys, not explicit parameters in the Python signatures.**
Unknown keys raise `TypeError`.

### Loading files versus constructing configurations in Python

| Call | Behavior |
| --- | --- |
| No `with_admin_config` call | Use restrictive `AdminConfig()`; do **not** read the machine-wide admin file |
| `.with_admin_config()` | Explicitly load the machine-wide admin file |
| `.with_admin_config(path="admin.toml")` | Load the specified admin file |
| `.with_admin_config(model_allowed_hosts=[...])` | Construct an admin policy from restrictive defaults, without reading a file |
| `.with_admin_config(path="admin.toml", model_allowed_hosts=[...])` | Load the file and replace the named fields |
| `.with_project_config()` | Load the normal default project config |
| `.with_project_config(path="config.toml")` | Load the specified project config |
| `.with_project_config(model="...", workspace="...")` | Construct from `AppConfig()` defaults, without reading the project config file |
| `.with_project_config(path="config.toml", model="...")` | Load the file and apply the specified overrides |

Administrative policy selection in the SDK does **not** change the mandatory
system policy used by `cli-agent`, `cli-agent-api` and `cli-agent-flow`.
Host-list overrides **replace** the existing list rather than appending.

### System prompt selection and prompt experiments

The SDK never automatically merges `workspace/.cli-agent/project.toml`
when an explicit `AgentBuilder.with_project_config()` is supplied.
However, the `[agent].system_prompt` field of an **explicitly loaded**
config file refers to a named UTF-8 prompt file directly inside the
workspace's `.cli-agent/` directory.

For controlled experiments, use the new **inline** SDK method:

```python
builder = (
    AgentBuilder()
    .with_project_config(path="config.toml", workspace=".")
    .with_system_prompt("Be precise, avoid unsupported claims.")
)
agent = builder.build()
target = builder.build_deepeval_target()
```

`with_project_config(system_prompt="research.md")` is also supported,
but its value is a **filename**, not literal instructions. The runtime
reads `workspace/.cli-agent/research.md` when the agent starts.

System prompt precedence is based on explicit Builder calls:

- `with_system_prompt(text)` replaces the current base system prompt
  with literal text; blank strings and oversized input are rejected.
- A later `with_project_config(path=...)` containing a file-backed
  system prompt, or `with_project_config(system_prompt="file.md")`,
  supersedes the inline override.
- Calling `with_project_config()` **without** defining a system prompt
  preserves any prior inline system prompt, even though the rest of that
  project configuration is reloaded.
- Explicit `with_project_config(system_prompt=None)` clears the previous
  inline override as well as the file-backed prompt selection.
- `build()` and `build_deepeval_target()` snapshot these settings;
  later Builder mutations do not change already built agents.

These calls customize the base system instructions only. Internal
security, network, MCP tool permissions and host constraints are not
weakened by overriding the base prompt.

### `with_admin_config(**overrides)`

Exactly these six keys are accepted:

| Key | Expected Python value | Purpose |
| --- | --- | --- |
| `model_allowed_hosts` | `list[str] \| tuple[str, ...]` | Hostnames permitted for LLM API requests |
| `mcp_allowed_hosts` | `list[str] \| tuple[str, ...]` | Hostnames permitted for networked MCP connections |
| `web_allowed_hosts` | `list[str] \| tuple[str, ...]` | Hostnames permitted for configured web providers |
| `model_credentials` | `list[ModelCredentialRule] \| tuple[ModelCredentialRule, ...]` | Whitelisted credential environment-variable names per model provider/host |
| `trusted_servers` | `list[TrustedMcpServer] \| tuple[TrustedMcpServer, ...]` | Trusted MCP server definitions |
| `web_providers` | `list[WebProviderConfig] \| tuple[WebProviderConfig, ...]` | Administrator-defined web provider connections |
| `telemetry_enabled` | `bool` | Permit local OpenTelemetry export (default `false`); project opt-in is still required |
| `allow_debug_trace` | `bool` | Permit sensitive local debug traces (default `false`); project opt-in is still required |

The dataclasses `ModelCredentialRule`, `TrustedMcpServer` and
`WebProviderConfig` come from `cli_agent.settings.admin_config`.
Host lists contain **hostnames only** (for example `"openrouter.ai"`), not
URLs, schemes or paths. For external model API credentials, a matching
`ModelCredentialRule(provider="openai", host="...", allowed_api_key_envs=(...))`
is required in addition to `model_allowed_hosts`.

Local tracing requires a grant from the selected SDK admin policy and an
explicit `[telemetry].enabled = true` in the loaded project configuration.
See [telemetry.md](../security/telemetry.md) for the two-layer contract. The SDK's
trusted application may choose its policy; it is not a mandatory machine-wide
security boundary.

### `with_project_config(**overrides)`

The following keys modify project configuration. The model-related fields
correspond to `ModelConfig` in `cli_agent.settings.config`.

| Key | Expected Python value | Notes / defaults |
| --- | --- | --- |
| `provider` | `str` | `"ollama"` (default) or `"openai"` |
| `model` | `str` | Model identifier; default `"qwen3.5:9b"` |
| `base_url` | `str` | Model API root URL; default `"http://localhost:11434/v1"` |
| `api_key_env` | `str \| None` | **Environment variable name**, not the secret; default `None` |
| `timeout` | `float` | Model request timeout in seconds; default `120.0` |
| `headers` | `dict[str, str]` | Extra model HTTP headers; `Authorization` is not accepted here |
| `context_length` | `int \| None` | Positive context size or `None` |
| `retry` | `ModelRetryPolicy \| dict \| None` | Configured model retry policy, equivalent to `[model.retry]`; default `None` (no retries) |
| `timezone` | `str \| None` | Agent's configured timezone |
| `evidence_compaction` | `EvidenceCompactionConfig \| dict` | Configures immediate compaction threshold, soft tool-result byte budget and recent source protection (same fields as `[agent.evidence_compaction]`). |
| `mcp_tool_timeout` | `float` | Per-MCP-tool timeout in seconds (including direct SDK calls and Knowledge reentry); default `600.0` |
| `planning_enabled` | `bool` | Enable adaptive preparation before Main (default `false`) |
| `max_planning_tool_calls` | `int` | Maximum read-only preparation tool calls (default `10`; zero disables tools in preparation) |
| `mcp_servers` | `list[McpServerConfig] \| tuple[McpServerConfig, ...]` | Project MCP definitions |
| `okf` | `OkfConfig \| None` | Optional OKF knowledge configuration |
| `knowledge_vector` | `VectorKnowledgeConfig \| None` | Optional vector knowledge configuration |
| `logging` | `LoggingConfig` | Project logging configuration; `debug_trace=True` requests a local trace if granted by the SDK admin policy |
| `max_pdf_pages` | `int` | Maximum PDF pages; default `100` |

These additional keys are accepted by `with_project_config`, but are
**SDK execution options**, forwarded to the runtime rather than stored as
`AppConfig` fields:

| Key | Expected Python value | Meaning |
| --- | --- | --- |
| `workspace` | `str \| Path` | Working directory; defaults to the process current working directory |
| `workspace_access` | `str \| None` | `"none"`, `"read"`, or `"write"` |
| `with_data` | `bool` | Enable built-in Data MCP |
| `with_mcp` | `tuple[str, ...]` | Named MCP servers to enable from admin configuration |
| `tool_allowlist` | `list[str] \| tuple[str, ...] \| None` | Exact exposed tool names; default `None` (no additional restriction) |
| `max_tool_calls` | `int \| None` | Shared main/sub-run tool-call budget per request; default `None` (legacy limit behavior) |
| `max_additional_knowledge_calls` | `int \| None` | Maximum additional Knowledge retrievals per request; default `None` (use `[agent].max_additional_knowledge_calls`, normally five) |
| `response_format` | `str` | `"text"` (default) or `"json"` |
| `context_files` | `tuple[Path, ...]` | Explicit local file contexts |
| `excluded_paths` | `tuple[Path, ...]` | Paths excluded from tool access |
| `mutation_protected_paths` | `tuple[Path, ...]` | Paths protected against changes |
| `retry_policy` | `ModelRetryPolicy \| None` | Explicit execution retry policy; replaces the configured `retry` policy if supplied |
| `approval_callback` | `ApprovalCallback \| None` | Async approval function; prefer `.with_approval_callback(...)` |
| `user_message_callback` | `Callable[[str, str \| None], Awaitable[None]] \| None` | Messages sent to the user |
| `add_web_context` | `tuple[str, ...]` | URLs to supply as context during SDK initialization |
| `trace_step` | `str \| None` | Optional trace correlation label; not a filename |

The configuration dataclasses are defined in
`cli_agent.settings.config`. `ModelRetryPolicy` is defined in
`cli_agent.models.model`. The builder validates model and policy settings;
values forwarded as runtime options are also subject to runtime validation.

### Explicit tool selection and per-request budgets

Use `tool_allowlist` to restrict the agent to exact exposed tool names,
independently of workspace access and approvals. MCP tools use the
`server__tool` naming convention (two underscores).

- `None` (or omitted): no additional allowlist restriction. Existing
  server activation, workspace permissions and approval policies still apply.
- `()` or `[]`: do not offer any tools; the implicit Knowledge preflight
  is also skipped.
- A nonempty tuple or list: only the listed, otherwise available tools
  are eligible. Internal plan, evidence, publication and sub-run tools
  must be listed explicitly if desired. Listing a tool does not activate
  its server, grant filesystem permissions, or approve its execution.

The same allowlist applies to the implicit Knowledge preflight and its
selection loop. Include `okf__knowledge_index` for OKF, and the OKF
navigation/read tools required by the configured corpus. Include
`vector__knowledge_search` for Chroma or hybrid vector retrieval.
Omitting the corresponding preflight tool skips that backend, even if it
is configured. Include both preflight tools for hybrid OKF/vector use.
To permit subsequent Knowledge retrievals initiated by the main agent,
also include `knowledge_reentry__request_additional_knowledge`.

Example: allow only image analysis among OS tools, alongside Chroma
Knowledge retrieval and optional plan/evidence tools. This assumes
`config.toml` contains a working model and Chroma configuration and the
applicable admin policy permits their endpoints and credentials.

```python
from cli_agent.sdk import AgentBuilder

async def approve(name, arguments):
    return name == "os__analyze_image"

agent = (
    AgentBuilder()
    .with_admin_config()  # explicitly use the system policy for this example
    .with_project_config(
        path="config.toml",
        workspace=".",
        workspace_access="read",
        tool_allowlist=(
            "os__analyze_image",
            "vector__knowledge_search",
            "knowledge_reentry__request_additional_knowledge",
            "agent__create_plan",
            "agent__update_plan",
            "agent__complete_plan_step",
            "agent__add_evidence",
            "agent__update_evidence",
        ),
        max_tool_calls=20,
        max_additional_knowledge_calls=2,
    )
    .with_approval_callback(approve)
    .build()
)

async with agent:
    for tool in await agent.list_tools():
        print(tool.name, tool.approval_required)
    result = await agent.ask("Answer the question using the available knowledge.")
    print(result.answer)
```

**Tool budgets:**

- `max_tool_calls` accepts a nonnegative integer or `None`.
  An explicit integer sets a shared budget for model-requested tools in
  the main and delegated sub-run loops, including additional Knowledge
  requests, internal tools and rejected attempts admitted to the budget.
  Parallel calls consume individual slots; calls beyond the remaining
  budget are rejected before execution. Once exhausted, no more tools are
  offered in these loops and the model is instructed to produce its final
  answer using existing context and evidence, stating uncertainty where
  needed. A model that repeatedly ignores this instruction without
  producing an answer can still fail the run.
- `max_tool_calls=0` disables model-requested main/sub-run tools from the
  beginning. It does not disable the initial Knowledge preflight.
  `None` preserves the legacy main-loop hard limit of 200 calls and the
  existing sub-run limits; it does not mean unlimited.
- `max_additional_knowledge_calls` accepts a nonnegative integer or
  `None`. Omitted or `None` uses `[agent].max_additional_knowledge_calls`
  from the loaded configuration (default five). Zero disables additional
  retrievals without disabling the initial Knowledge phase when planning is off. Duplicate or invalid questions do not start a
  new retrieval. After exhaustion, the reentry tool is removed and the
  model is instructed to answer with existing context; other allowed tools
  remain available until their own budget is exhausted.
- Both counters start fresh for each regular `ask()` request, including
  requests in a persistent session. The initial Knowledge phase and
  internal calls during Knowledge retrieval use their own existing
  limits, not the shared main/sub-run budget. Direct host-initiated
  `agent.mcp.call_tool()` operations are not model-loop budget entries.
  The allowlist and normal approval checks still apply to direct MCP calls.

`agent.list_tools()` reports the currently offered main-agent tools;
Knowledge-phase-only tools are not listed there. The limits control
model-driven investigation, not the number of LLM requests or total token
consumption.

### API keys: external OpenAI-compatible API (example: OpenRouter)

**Do not pass the secret as `api_key`, and do not embed it in
`base_url` or `headers`.** The supported mechanism is `api_key_env`.
Set the environment variable in the shell or your secret manager **before
starting the agent**:

```bash
# Linux/macOS; set the real value in your environment, not in source control:
export OPENROUTER_API_KEY="your-secret-from-your-secret-manager"
```

PowerShell equivalent: `$env:OPENROUTER_API_KEY = "your-secret"`.
For example, if the variable has been supplied by your environment:

```python
from cli_agent.sdk import AgentBuilder
from cli_agent.settings.admin_config import ModelCredentialRule

agent = (
    AgentBuilder()
    .with_admin_config(
        model_allowed_hosts=["localhost", "openrouter.ai"],
        model_credentials=[
            ModelCredentialRule(
                provider="openai",
                host="openrouter.ai",
                allowed_api_key_envs=("OPENROUTER_API_KEY",),
            )
        ],
    )
    .with_project_config(
        provider="openai",
        model="openai/gpt-4o-mini",
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
        workspace=".",
        workspace_access="read",
    )
    .build()
)

async with agent:
    result = await agent.ask("Hello")
    print(result.answer)
```

The two layers have separate responsibilities:

- **Project config:** `api_key_env="OPENROUTER_API_KEY"` tells the model
  client which environment variable to read. It does **not** contain the key.
- **Admin config:** `model_allowed_hosts` allows the endpoint;
  `model_credentials` authorizes sending that named variable to the exact
  `provider="openai"` / `host="openrouter.ai"` combination.

The library reads the environment variable when constructing the model
client during `agent.start()`. If it is unset or empty, startup fails.
If the external host is not allowed, or its credential variable is not
whitelisted for the provider/host, startup also fails. No secret is stored
in the project TOML or the builder arguments.

For the local Ollama default, no API key is needed:

```python
agent = (
    AgentBuilder()
    .with_project_config(
        provider="ollama",
        model="qwen3.5:9b",
        base_url="http://localhost:11434/v1",
    )
    .build()
)
```

Localhost model endpoints do not require a remote-host
`ModelCredentialRule`. If using an OpenAI-compatible **local** model
endpoint that requires authentication, set `provider="openai"` and
`api_key_env="NAME_OF_LOCAL_KEY_VARIABLE"`; localhost is exempt from
the remote credential allowlist.

### Other builder signatures

```python
def with_event_callback(self, callback: Any) -> AgentBuilder: ...
def with_default_event_callback(self, *, verbose: bool = False) -> AgentBuilder: ...
def with_approval_callback(self, callback: Any) -> AgentBuilder: ...
def register_tool(
    self, function: Any, *, name: str | None = None,
    description: str | None = None,
) -> AgentBuilder: ...
def build(self) -> Agent: ...
```

## Structured progress, tool history and approvals

Console progress is opt-in; without a callback there is no console output:

```python
agent = (
    AgentBuilder()
    .with_project_config(workspace=".", workspace_access="read", with_data=True)
    .with_default_event_callback(verbose=False)
    .build()
)

async with agent:
    result = await agent.ask("Analyze the measurements.")
    print(result.answer)
    for call in result.tool_calls:
        print(call.name, call.status, call.duration_ms)
```

Use `.with_default_event_callback(verbose=True)` for more detailed progress,
or `.with_event_callback(my_callback)` for a custom synchronous or asynchronous
callback receiving an `AgentEvent`. Events have a per-request `run_id`,
`type`, optional `tool`, `call_id`, `status`, `phase` and
`duration_ms`. Every successful `AgentResult` includes the bounded
`events` and `tool_calls` tuples regardless of whether console output is
enabled. Events deliberately never include model prompts, tool arguments,
raw tool results or credentials.

A dedicated bounded event-consumer queue prevents a slow presentation callback
from blocking the MCP-owning worker. Consumer exceptions are logged, not
propagated to the active model/tool operation. A saturated callback queue may
drop live notifications; the independent run history is not affected until
its documented safety cap.

Approvals use an independent callback:

```python
async def approve(tool: str, arguments: dict) -> bool | str:
    return False  # default deny; True for once, "session" for this session

agent = (
    AgentBuilder()
    .with_project_config(workspace=".", workspace_access="write")
    .with_approval_callback(approve)
    .with_default_event_callback()
    .build()
)
```

Only `True` grants one call and `"session"` grants this tool for the
session. All other values deny the call. Without an approval callback,
approval-requiring actions are denied. The `approval_requested` and
`approval_decided` event metadata are observable but never grant access.


## Optional structured tool argument trace (Python SDK only)

The SDK exposes `AgentResult.tool_calls` with tool name, call ID, status
and duration by default. Sensitive tool arguments are **disabled by default**
and never appear in `AgentEvent`, console progress, or outgoing LLM context.
Use explicit opt-in for controlled diagnostics or benchmark runs:

```python
agent = (
    AgentBuilder()
    .with_project_config(path="config.toml", workspace=".")
    .with_tool_trace(
        include_arguments=True,
        redact_keys=("document_body", "internal_reference"),
    )
    .build()
)
async with agent:
    result = await agent.ask("Find authentication requirements")
    for call in result.tool_calls:
        print(call.name, call.input_parameters, call.arguments_truncated)
```

- The built-in redaction covers fields such as `password`, `secret`,
  `token`, `api_key`, `authorization`, and `cookie`, including
  nested dictionaries and lists. `redact_keys` adds custom field names.
  Redaction is **best effort**, not guaranteed secret detection.
- Each call is limited to 8 KiB of JSON, each run to 64 KiB and
  at most 256 recorded calls. Oversized or unserializable parameters are
  **omitted entirely** (`input_parameters=None`) and
  `arguments_truncated=True` distinguishes omission from unavailable
  arguments. The actual executed tool inputs are never changed.
- Tool outputs are not captured; general SDK events remain metadata-only.
- Treat `AgentResult.tool_calls` as sensitive data when capture is
  enabled; avoid writing unredacted arguments to logs or external systems.
  The opt-in is per SDK builder/agent; it never modifies global configuration.

## Optional Knowledge retrieval trace (Python SDK only)

By default SDK answers expose only metadata-only ToolCallRecord / AgentEvent
objects. You can explicitly opt into a structured, bounded trace of the
Knowledge **retrieval and selection** pipeline:

```python
from cli_agent.sdk import AgentBuilder

agent = (
    AgentBuilder()
    .with_project_config(path="config.toml", workspace=".")
    .with_knowledge_trace(include_content=True)
    .build()
)
async with agent:
    result = await agent.ask("Which requirements apply?")
    trace = result.knowledge_trace
    if trace is not None:
        for search in trace.searches:
            print(search.backend, search.stage, [h.source for h in search.hits])
        print([hit.source for hit in trace.selected])
        if trace.complete_selected_content:
            retrieval_context = [hit.content for hit in trace.selected]
```

- `.with_knowledge_trace()` captures **metadata only** (no source text).
- `.with_knowledge_trace(include_content=True)` includes bounded, host-verified
  retrieved text in `trace.searches[*].hits` and selected content in
  `trace.selected` for notebook evaluation. There is a 512k character
  cumulative text cap and hard caps on searches, hits and selected entries.
  `trace.truncated` signals incomplete capture; do not use truncated
  selected context for automated faithfulness/recall metrics.
- `trace.calls` records initial Knowledge invocation and further
  Knowledge reentry calls, including completion status and duration.
- Chroma search hits include IDs, source, rank (per search), metadata and
  distance when provided by the backend. Selected hits reflect the **actual
  context sent to the main agent**, rather than every candidate from search.
- OKF search hits are path/score candidates (when a vector index is enabled),
  while `knowledge_read` yields verified Concept text. Selected OKF
  Concepts contain a source path and full content, not automatically
  a passage-level chunk ranking.
- The trace is isolated per `ask()`, includes only data already retrieved
  through normal Knowledge execution, and does **not** modify selection,
  prompts, model responses, authorization or runtime events.
- The SDK never includes raw Knowledge content in its existing
  `AgentEvent` callbacks. The trace is returned to trusted Python code only.
  Do not log/upload/store sensitive source texts without appropriate controls.
- When no Knowledge backend is active, an explicitly enabled trace is empty;
  disabled tracing returns `result.knowledge_trace is None`.

For a benchmark, compare selected trace sources to the required sources in
goldens to distinguish retrieval misses from selection misses. An observed
retrieval hit does not prove the model actually *used* a passage in reasoning.
A question may trigger multiple searches; `rank` is local to each search,
not a globally calibrated score across different queries.

## Session reset, token usage and server controls

These methods are serialized with `ask()` on the same MCP-owning worker.
A reset queued during a request runs only after that request completes.

```python
async with agent:
    result = await agent.ask("Analyze the data.")
    print(result.usage.total_tokens)          # This request, if provider-reported
    print(result.session_usage.total_tokens)  # Since start() or last reset()

    for tool in await agent.list_tools():
        print(tool.name, tool.enabled, tool.approval_required)

    await agent.disable_server("os")
    await agent.enable_server("os")

    await agent.reset_history()  # Conversation, evidence, temporary artifacts
    await agent.reset()          # Also session approvals, tool/server state, usage baseline
```

Token counts are **not estimates**. When any model response within the
reported interval lacks usage metadata, the corresponding totals are `None`.
`model_calls`, `reported_calls`, and `unreported_calls` indicate
coverage. Sub-agent calls sharing the model usage log count toward the totals.
A full reset starts a fresh logical usage interval but does not erase the
underlying provider's historical accounting.

`list_tools()` only describes currently offered tools; it does not start
disabled external MCP servers. For each tool the SDK returns the exposed name,
server, description, input schema, enabled flag, and whether an approval is
required for that tool under the current session/policy.

`reset_history()` preserves existing approvals and server activation;
`reset()` clears session-only approvals, restores tool visibility and the
initial server/OKF activation state. Servers whose activation did not change
are not reconnected. A previously disabled server may need to reconnect
when restored to its initial enabled state. Neither reset alters AdminConfig.

## Read-only session state, JSON parsing and published artifacts

```python
async with agent:
    state = await agent.get_state()
    print(state.enabled_servers, state.history_length, state.approved_tools)

    result = await agent.ask("Return a JSON analysis and publish the CSV.")
    print(result.parsed)  # Parsed JSON if response_format="json"; otherwise None
    for artifact in result.artifacts:
        print(artifact.name, artifact.mime_type, artifact.size)
        artifact.save("reports")  # Existing directory or explicit new file
```

`get_state()` is serialized with requests. It returns metadata about history
length, enabled/disabled servers, approved/disabled tools, OKF and reported
usage. It never returns raw prompts, tool outputs or credentials.

`AgentResult.parsed` uses strict JSON parsing only when the session's
`response_format` is `json`. Text-mode responses retain `parsed=None`.
JSON object, list and scalar values are preserved without coercion.

`AgentResult.artifacts` contains only explicitly published MCP result
artifacts, never every temporary workspace file. They are validated through
the existing registered-artifact store and immediately snapshotted as bytes.
Consequently `read_bytes()` works even after later requests remove the
original temporary MCP files. `path` is `None` until the caller explicitly
uses `save(path)`, which uses exclusive creation and refuses overwriting.
To bound memory use, at most 32 published artifacts and 64 MiB of artifact
data may be snapshotted per request.

## Python functions as tools

Register annotated Python callables without running a separate MCP process:

```python
from cli_agent.sdk import AgentBuilder

def average(values: list[float]) -> float:
    """Calculate the arithmetic mean of numeric observations."""
    return sum(values) / len(values)

async def approve(tool: str, arguments: dict) -> bool | str:
    return tool == "python__average"

agent = (
    AgentBuilder()
    .with_project_config(workspace=".")
    .register_tool(average)
    .with_approval_callback(approve)
    .with_default_event_callback()
    .build()
)

async with agent:
    result = await agent.ask("Use the average tool for [2, 4, 6].")
    print(result.answer)
```

Registered functions appear as `python__<function_name>` and participate in
the normal tool schema validation, approval callback, tool events, and model
history. Without a callback or prior session approval, execution is denied.
Both synchronous and asynchronous functions are accepted. A synchronous
function runs in a worker thread; Python cannot forcibly interrupt a thread
that has already begun execution.

Python functions are **trusted application code running with the privileges
of the embedding interpreter**. No sandbox or special filesystem/network
restrictions are imposed on their bodies. The caller is responsible for
choosing functions to expose. Registration is per builder/agent instance,
never global. The model only receives the generated JSON schema and
description. Functions must accept named, type-annotated parameters and return
a JSON-serializable object or text; oversized results become tool errors.

## Add arbitrary Python values as reference context

`await agent.add_context(value, *, name=None)` accepts **any object**
that can be converted with `str(value)`. It returns a stable context ID,
for example `"sdk:0"`. The conversion happens when the method is called;
the original Python object is not retained or watched for later changes.

```python
async with agent:
    await agent.add_context({"measurements": [3, 5, 8]}, name="sensor-data")
    await agent.add_context(my_dataframe.to_string(), name="table")
    result = await agent.ask("Evaluate these reference measurements.")
```

The value is included in the same **untrusted reference-context data layer**
used by file and web context. It is not a system prompt and cannot override
the runtime's instructions or approvals. Contexts stay active across subsequent
`ask()` calls, including `reset_history()` and `reset()`, until the
agent is closed. Calls are queued behind any in-progress request.

An ordinary string containing a URL remains a string: `add_context`
**does not fetch web pages or read file paths**. Use `context_files`
and `add_web_context` for explicit file/web loading.

To avoid unbounded model-context growth the SDK limits values to 128 KiB
each, 32 contexts, and 512 KiB combined. Strings are not truncated
silently: oversized input raises `ValueError`.

## Direct MCP tool calls (without an agent run)

The SDK exposes the existing MCP sessions through `agent.mcp.call_tool`.
These calls are serialized on the same worker that owns the MCP sessions:

```python
async with agent:
    result = await agent.mcp.call_tool("os__read_file", "Datei.txt")
    print(result.text)

    # Explicit named arguments are also supported.
    result = await agent.mcp.call_tool("os__read_file", {"path": "Datei.txt"})
    # Or: await agent.mcp.call_tool("os__read_file", path="Datei.txt")
```

A positional value is accepted **only if the registered schema defines
exactly one property**; otherwise supply an argument dictionary. The result
is a `DirectMcpResult(name, text, is_error, structured_content)` and retains
structured MCP output when provided. A tool-level error is returned with
`is_error=True`; schema violations, denied approvals and transport failures
raise Python exceptions.

A direct call does **not** ask the model, append any conversation messages,
register evidence, modify the plan, or appear as an LLM-generated tool call.
It does not trigger SDK agent-run events. It can still affect external files,
services or resources through the executed tool. All normal availability,
schema validation, tool timeouts, and approval policies apply. The approval
callback is used for tools requiring approval, including session approvals.

Direct calls share the MCP-owning worker with `ask()` and cannot run
concurrently with an agent request on that agent. Use `agent.list_tools()`
to inspect available tool names, schemas and approval requirements.


## Read-only Chroma RAG (without Agent or API endpoint)

The standalone Python SDK **only reads externally prepared Chroma collections**.
It does not extract documents, split text, build embeddings for records, index
files, upsert chunks, or delete records. Your separate ingestion scripts
(e.g. PyMuPDF pipelines) own the entire writing process and metadata.

Install the optional `rag` extra (this does not change the default core dependencies):

```bash
pip install 'shuewe-cli-agent[rag]'
```

For the full CLI installation from a source checkout, including Web UI and ChromaDB, use `pipx install '.[web,rag]'`.

Create a Chroma collection using an external indexing script and persist
these collection metadata keys to identify its embedding space:

| Collection metadata | Value example |
|---|---|
| `cli_agent_embedding_provider` | `ollama` |
| `cli_agent_embedding_model` | `embeddinggemma` |
| `cli_agent_embedding_endpoint` | `http://localhost:11434` |

Your indexing process supplies one **complete text chunk** as Chroma's
`document` with its precomputed embedding. Put the origin in each record's
metadata as `source`; other metadata (page, section, document ID, etc.)
is preserved.

For example, a separate ingestion program can use Chroma directly:

```python
import chromadb

client = chromadb.PersistentClient(path="./chroma_db")
collection = client.get_or_create_collection(
    "knowledge",
    metadata={
        "cli_agent_embedding_provider": "ollama",
        "cli_agent_embedding_model": "embeddinggemma",
        "cli_agent_embedding_endpoint": "http://localhost:11434",
    },
)

# Use your ingest pipeline's real embedding for this text.
collection.upsert(
    ids=["handbook.pdf:page-17:chunk-0"],
    documents=["OAuth2 is used for service authentication."],
    embeddings=[embedding_from_your_ingestion_pipeline],
    metadatas=[{"source": "handbook.pdf", "page": 17}],
)
```

The SDK reads the same collection independently:

```python
from cli_agent.sdk import open_vector_rag

rag = open_vector_rag(
    database="./chroma_db",
    collection="knowledge",
)

hits = await rag.search("How does authentication work?", limit=5)

for hit in hits:
    print(hit.id, hit.source, hit.distance)
    print(hit.content)      # The entire matched chunk, NOT a document preview
    print(hit.metadata)     # All Chroma metadata, including page, section, etc.
```

`open_vector_rag()` does not create a database or collection. It requires
an existing Chroma PersistentClient database (`chroma.sqlite3`).
If the ingest pipeline did not write the three embedding metadata fields,
supply them explicitly:

```python
rag = open_vector_rag(
    database="./chroma_db",
    collection="knowledge",
    provider="ollama",
    model="embeddinggemma",
    base_url="http://localhost:11434",
)
```

When persisted metadata exists, explicit settings must agree with it. The
embedding provider is only used for **query embeddings**. The actual vector
search is `collection.query(query_embeddings=...)`; cli-agent never asks
Chroma to embed or persist source chunks. Query embeddings must be generated
using the same model, endpoint and embedding space as ingestion. Same vector
dimension alone does not guarantee compatibility.

`rag.search(query, limit=5, where=None)` returns a tuple of `VectorRagHit`
instances with `id`, `record_id` (alias for `id`), `content`, `source`,
`metadata`, and `distance`. Chroma distances are returned unchanged:
smaller means closer; they are **not** normalized similarity percentages.
The optional `where` is passed as a Chroma metadata filter.

For an OpenAI-compatible remote embedding endpoint, pass
`api_key_env="MY_EMBEDDING_KEY"` and an explicit `admin_config`
authorizing the provider, host and credential environment variable. Default
`AdminConfig()` allows only local model endpoints. No API key is stored
in Chroma's collection metadata.

**Read-only semantics:** The SDK does not expose write methods, but Chroma
`PersistentClient` is not a physical read-only database handle. Chroma may
need file-system write permissions at initialization. Use a stable database
snapshot while the SDK reads it, with no concurrent ingestion writes into
that same persistent directory. For truly read-only mounts or simultaneous
writers from independent processes, consider a separate Chroma server and
a dedicated read-only client/access-control boundary.

This new SDK replaces the earlier standalone SQLite file-indexer API:
`build_vector_rag`, `VectorRagBuildResult`, `rag.add_record()`,
and `preview` are no longer available through `cli_agent.sdk`.
The existing internal OKF vector retrieval subsystem and its CLI remain
separate and unchanged.


### Image input

Enable a multimodal Vision model in TOML, or set
`vision={"enabled": True}` in `AgentBuilder.with_project_config(...)`.
For a running SDK agent:

```python
from pathlib import Path
from cli_agent.sdk import ImageAttachment

image = ImageAttachment("image/png", Path("screenshot.png").read_bytes())
result = await agent.ask("What does this error mean?", images=[image])
```

The caller supplies image bytes explicitly; no workspace tool or separate approval is needed for this user input. PNG/JPEG, four images per message, 4 MiB per image and 8 MiB per message are supported. New attachments run a tool-free `image_extraction` phase before Planning and Main. The resulting text is retained as a reference source, not a verified evidence. Original images are kept separately in a bounded 8 MiB session archive and sent only for initial extraction, targeted re-extraction (up to three per turn), or validation of image-linked evidence. Reset clears both. With `vision.enabled = false`, attachments are rejected and `os__analyze_image` and `agent__request_image_extraction` are unavailable. The Vision model inherits the effective main configuration unless overridden; the main model can be text-only. See [OS MCP Vision](../mcp/mcp-os.md#optional-image-analysis-vision).

## Native phase agents (experimental SDK-only extension)

The six fixed phase entry points expose **actual `pydantic_ai.Agent` objects**.
Planning, Knowledge, Main and Sub return a fresh session-bound native agent by
default. Its constructor registers a native dynamic external toolset and a
native capability. The model, trusted instructions, and the per-phase tool
scope come from the configured cli-agent. The SDK worker owns the live MCP
sessions and remains exclusively reserved while the native graph runs.
There is no second agent loop hidden behind the returned agent.

Obtain the definitions before or after entering the SDK, but run tool-bearing
ones only while the SDK is started. Tools are resolved from the current policy,
servers and skills at run time, so disabling a server changes the next run's
catalog even when reusing the same native Agent object. The caller does not
have to pass product toolsets to `run()`.

```python
from cli_agent.sdk import AgentBuilder
from cli_agent.sdk.phases import KnowledgeDependencies, KnowledgeOutput

async with (AgentBuilder()
            .with_admin_config(path="admin.toml")
            .with_project_config(path="config.toml")
            .build()) as sdk:
    knowledge = sdk.get_knowledge_agent()
    deps = KnowledgeDependencies()
    result = await knowledge.run("How does the AuthManager work?", deps=deps)
    assert isinstance(result.output, KnowledgeOutput)
    # Selected host-issued references and advisory assessment.
    print(result.output.source_refs)
    print(result.output.summary)
    # Verified selected source snapshots, assembled by the host.
    print(deps.retrieved)
    # Standard Pydantic AI interfaces for graph inspection:
    print(knowledge.toolsets)
    print(result.all_messages())
```

Knowledge requires an active configured backend. It executes the normal
host-initiated index/search preflight, then exposes the authorized follow-up
tools; selection is checked against the fresh host source registry.
Planning exposes only read-only preparation tools and may invoke Knowledge.
Main exposes the configured working tools with the original approval, schema,
workspace, source-registration and tool-budget broker.
Sub uses the normal delegated scope (no further sub-runs, no coordinator plan,
no implicitly delegated skills or findings; requires enabled sub-runs).
Image extraction and evidence validation are intentionally tool-free and can
run detached, using explicit native inputs.

Standalone native runs use their own `message_history` and fresh task state
rather than the SDK chat transcript or its evidence ledger. A native run is
not an `ask()` call: it does not automatically invoke all preceding phases,
install a plan in Main, or persist the native history in the SDK. Supply a
validated plan or selected Knowledge as explicit native history when composing
phases. SDK session permissions, approvals, active skills and artifact storage
are shared, and completed effects (such as authorized file writes) are real.
Concurrent runs and SDK operations are serialized; do not reenter the same
SDK from a native run or its callbacks. Tool-bearing runs require a nonempty
text prompt. Closing the SDK ends the session-bound access.

Use `get_*_agent(detached=True)` when only the configured model, phase
instructions and typed contracts are desired (for example to attach your own
backends or to substitute a phase in a different SDK). It omits the native
session toolset and lifecycle capability. The SDK does not expose raw MCP
connections. For individually reusable tools see the
[native toolset factories](../mcp/native-builtin-toolsets.md).

| Getter | Builder override | Native result type |
| --- | --- | --- |
| `get_planning_agent()` | `with_planning_agent(agent)` | `PlanningOutput` |
| `get_knowledge_agent()` | `with_knowledge_agent(agent)` | `KnowledgeOutput` |
| `get_main_agent()` | `with_main_agent(agent)` | `str` |
| `get_image_extraction_agent()` | `with_image_extraction_agent(agent)` | `str` |
| `get_evidence_validation_agent()` | `with_evidence_validation_agent(agent)` | `EvidenceValidationOutput` |
| `get_sub_agent()` | `with_sub_agent(agent)` | `SubAgentOutput` |

Types are exported from `cli_agent.sdk.phases`. Use the matching
`*Dependencies` type (or a native agent with no declared dependencies).
`PlanningOutput.plan` is nullable. The model-facing input schema contains a
`goal` and up to 16 nonblank step descriptions (strings), e.g.
`{"plan":{"goal":"Investigate","steps":["Read source","Compare results"]}}`.
The host assigns deterministic `step_1`, `step_2`, ... IDs and pending statuses.
SDK consumers still receive the existing typed `Plan` and `PlanStep` objects;
fully validated legacy pending step objects remain accepted for compatibility.
The structured outputs are native Pydantic schemas;
models must support the selected native output mode. The managed default
runtime still accepts its existing JSON-text wire protocol for compatibility.
Image extraction and Main use plain text. Image extraction getter requires
explicitly enabled Vision and uses the resolved Vision model.

`KnowledgeOutput` is the shared selection contract for managed JSON-text
retrieval, session-bound native agents, detached agents and SDK replacements:

| Field | Meaning |
| --- | --- |
| `source_refs` | Up to 200 unique host-issued references to delivered tool results (e.g. `K1`) |
| `summary` | Optional advisory assessment, at most 4000 characters |
| `coverage` | `complete`, `partial` or `unknown`; complete requires sources and no open questions |
| `open_questions` | Up to 8 objects containing nonblank question and reason and a high/medium/low priority |

Only the host selects actual source snapshots and derives `found_content`,
`reason_code` and `retrieval_incomplete`. Model summaries and coverage are not
evidence. Pass a fresh `KnowledgeDependencies()` to receive the host-assembled
retrieval payload in `deps.retrieved` and its selected references in
`deps.known_source_refs`; the selection and content may be empty. Managed and
session-bound runs ignore caller-supplied reference grants.

For a standalone sub-run, `SubAgentDependencies.evidences` exposes the
selected, source-linked findings from the temporary ledger. Detached Knowledge
use requires caller-provided search/read tools and a host-populated
`known_source_refs` registry. Neither dependency set is itself proof of
provenance. See the [migration guide](../configuration/v1.2.0-migration-guide.md#knowledge-sdk-contract)
for the previous development contract.

The exported native graph uses Pydantic AI's own history and usage handling.
It shares the product preparation, scope and effect broker with the managed
runtime but does not reproduce its per-request transcript projection,
compaction, all retry/fallback behavior, or SDK `AgentResult` event stream.
The native result and caller-owned history can contain source data. Treat
embedding code, custom native tools, provider overrides and additional
capabilities as trusted Python extensions; they are outside product policy.

### Replace a phase in a managed SDK run

```python
from pydantic_ai import Agent as NativeAgent
from cli_agent.sdk.phases import PlanningDependencies, PlanningOutput

replacement = NativeAgent(
    "openai:your-local-model",  # configure this trusted extension's provider
    instructions="Return a practical short plan with pending steps.",
    deps_type=PlanningDependencies,
    output_type=PlanningOutput,
)

async with (AgentBuilder()
            .with_project_config(planning_enabled=True)
            .with_planning_agent(replacement)
            .build()) as sdk:
    answer = await sdk.ask("Inspect the project")
```

A supplied agent must use the exact phase output type and compatible dependency
type. It is intentionally retained by reference (the builder snapshots the
mapping, not the mutable native agent). Getters return the supplied override
when present. A session-bound export cannot be substituted into another managed
phase; use a detached definition instead, so that the target runtime alone
supplies managed effects. Do not mutate it or run it concurrently while it is used by a
managed SDK run. A setter does not enable a disabled phase or configure a
missing Knowledge backend. It replaces that phase only when the normal product
orchestration invokes it, including Knowledge reentry and delegated runs.

Handoffs are normal native `message_history`, including the scoped user/task
messages, validated planning handoff and retrieved reference data. Do not
forward the entire planning graph's tool-call transcript to Main. The product
retains ownership of persistent dialogue, plan installation, source and
artifact registration, and independently validates replacement outputs.

A managed replacement receives the dynamically offered product toolset through
native deferred calls (except the isolated tool-free phases). Tool calls through
that set are routed through product scope, budget, argument validation and
applicable approval checks. It is **not** authorized to resolve arbitrary foreign
native approval requests. Custom tool calls supplied by the replacement itself
are not product tool calls. The experimental replacement path uses native
history during that run, rather than the standard managed graph's per-model-call
history projection/compaction; its own tools, provider, logging, cancellation and
usage remain the extension host's responsibility. The SDK reports bounded phase
lifecycle events and available native response usage; not all external provider
activity is observable.

**Security boundary:** `with_*_agent()` is a trusted Python extension API,
comparable to installing code in the host process. Foreign agents can access
host resources, use another provider, register their own tools, transmit
sensitive data, enable instrumentation, or bypass product approvals through
such independent effects. Passing a compatible schema is not a security review.
Replacing the grounding verifier also changes who assesses support. Do not use
arbitrary foreign agents in a deployment that relies on the standard product's
security guarantees. Overrides are SDK-only, never loaded from project or admin
TOML; metadata-only security audit records identify active overrides. Plain SDK
runs without any overrides keep the existing managed graphs and policy paths.
