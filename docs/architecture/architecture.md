# Code architecture

**Current package structure and import paths:** See [`src/cli_agent/ARCHITECTURE.md`](../../src/cli_agent/ARCHITECTURE.md) and the package-level README files. The historical flat `src/cli_agent` layout has been removed; no root-level alias modules remain.

This guide provides an overview of the current Python implementation: application entry points, state ownership, model/tool loops, and the boundaries where security and policy checks apply. It focuses on major components. Individual helpers and special cases are documented in their corresponding modules.

## Runtime and integration surfaces

The runtime is shared by the managed CLI, local Agent API/browser UI and
declarative Flow Runner. The Python SDK embeds the same agent capabilities,
but the integrating application is trusted to select its own policy and
callbacks; it is not an immutable machine-wide policy boundary.

```mermaid
flowchart TD
    CLI["CLI / one-shot"] --> R["Product session + Pydantic AI graph"]
    UI["Local browser UI / Agent API"] --> R
    F["Flow Runner"] --> R
    SDK["Python SDK (trusted host application)"] --> R
    P["Managed administrative policy"] -.-> CLI
    P -.-> UI
    P -.-> F
    R <--> L["Configured LLM"]
    R <--> M["MCP tools and Skills"]
    R <--> K["OKF / vector Knowledge"]
    R <--> S["Optional sandbox"]
```

See [data-flow.md](data-flow.md) for actual data movements, persistence and
trust boundaries, and the [Pydantic AI component map](pydantic-ai-integration.md)
for the native engine, extensions and detailed DFDs; the diagram above is a
component overview.

## Entry point and composition

The standard entry point is `src/cli_agent/interfaces/cli.py`, which:

1. Parses CLI arguments.
2. Loads user `config.toml` and machine-wide `admin_config.toml`.
3. Applies CLI overrides.
4. Creates the selected `ModelClient`.
5. Prepares MCP and approval configuration.
6. Validates file/prompt/output options.
7. Creates and starts the concrete agent.

The primary runtime agent is currently `ContextFileCliAgent`. For historical reasons, `cli.py` imports it under the local alias `WebContextCliAgent`:

```python
from cli_agent.context.file_context import ContextFileCliAgent as WebContextCliAgent
```

Actual inheritance:

```text
ContextFileCliAgent
        |
        v
WebContextCliAgent
        |
        v
CliAgent
  |- McpLifecycleMixin
  +- ConversationMixin
```

## Main agent classes

### `CliAgent` (`agent.py`)

`CliAgent` is the central agent state object. It holds the workspace/configuration path, `ModelClient`, configured MCP servers, logging configuration, network/MCP policy, conversation history, active MCP sessions, tool metadata/routes, enabled/disabled servers, trusted/untrusted MCP instructions, OKF/Knowledge state and session auto-approvals.

Shared helper logic includes system prompt assembly, placeholder expansion (e.g. `{python}`, `{workspace_directory}`), identity-bound trusted MCP checks, auto-approval contract verification, tool approval decisions and admin-gated local debug tracing. The main agent functionality is distributed across two mixins.

### `McpLifecycleMixin` (`agent_mcp.py`)

This mixin manages MCP connection lifecycle:

- Start and stop MCP servers.
- Establish stdio and `streamable_http` connections.
- Resolve external stdio name references to administrative `[[mcp.trusted_servers]]` launch profiles.
- Discover tools via `list_tools()`.
- Validate tool metadata and schemas.
- Generate exposed names in `server__tool` form uniformly for all MCP servers, including built-in OS, Data and OKF. Standalone native capabilities use their own raw tool names.
- Map exposed tools to guarded built-in sessions or raw external `NativeMCPSession` routes; external MCP lifecycle and discovery use native `MCPToolset`.
- Classify MCP instructions as trusted/untrusted.
- Enable or disable servers during a session.
- Start the separate internal OKF MCP server.

A conceptual tool route looks like:

```text
"search__start_search"
        |
        v
(NativeMCPSession, "start_search", ServerConfig)
```

External stdio servers have an additional launch boundary:

```text
config.toml
[[mcp_servers]]
name = "compose"
       |
       v
admin_config.toml
[[mcp.trusted_servers]]
name = "compose"
transport = "stdio"
command = "..."
args = ["--project-directory", "{workspace_directory}"]
       |
       v
cli-agent materializes the admin profile
and resolves the agent's own workspace
       |
       v
stdio child process
```

Ordinary project configuration therefore cannot change the executable, argument structure or environment of an external stdio server. The agent binds the workspace itself; it is not a model-controlled tool parameter.

The mixin has no separate independent state; it operates directly on the `CliAgent` instance, including `_sessions`, `_tool_routes`, `_server_tools` and `_active_servers`.

### `ConversationMixin` (`agent_conversation.py`)

This mixin orchestrates one user request. Simplified flow of `ask(prompt)`:

```text
ask(prompt)
   |
   +-- optional image extraction (native tool-free Agent; text observations)
   |
   +-- if Planning enabled: separate native Planning Agent
   |      +-- focused Knowledge Agent calls within the shared budget
   |      +-- validated preparation handoff
   |
   +-- otherwise: optional initial Knowledge Agent
   |
   +-- assemble transient reference context
   |      +-- untrusted MCP instructions / selected Knowledge
   |      +-- explicit web and local file context
   |
   +-- assemble product working_messages (text dialogue, context, prompt)
   |
   +-- _run_model_loop(...) -> native ProductPhase -> Agent.run()
          +-- optional scoped Knowledge reentry, sub-runs, evidence validation
```

The synthetic reference message is **not** persisted in `self.history`.
The dialogue history retains the raw user request and final assistant answer.
Model-visible original user messages can carry stable C references without
changing the stored dialogue. Separate evidence state may retain referenced
source snapshots; explicit session saves can persist them. See
[evidence-source-validation.md](../knowledge/evidence-source-validation.md) and
[data-flow.md](data-flow.md).

Trusted MCP instructions are the exception: built-in instructions and instructions from an identity-matched external server explicitly approved with `trust_instructions = true` are included in the system prompt. Other external instructions are still visible to the model, but only as untrusted reference data.

`ConversationMixin` also implements support for tool errors, result compression and OKF selection.

## Preparation, evidence and delegated work

With optional adaptive planning enabled, a bounded preparation phase can
request Knowledge and establish a plan before the main loop when the task
requires coordination or nontrivial dependent work. It sees the conversation,
common project guidance, active skill context, reference context (including
applicable MCP instructions) and existing findings, but not an informational
catalog of Main or delegated worker tools. It plans independently verifiable
outcomes; Main and workers select the actual execution tools within their
respective scopes. Planning outputs a goal and step descriptions; the host
assigns pending step IDs. The normalized plan and evidence requirements are
unchanged. Native sub-run output uses the output tool and its bounded graph
retries; text-only clients use the JSON repair fallback, never both.
Simple lookups and straightforward
calculations may return no plan; Main may create one later if the task turns out
to be complex. Simple planless answers need not create evidence just to restate
tool results. Completed plan steps still require accepted evidence references.
Preparation does not receive arbitrary MCP, OS, sandbox or mutation tools.
The main loop can request further Knowledge within the configured shared budget.

Evidence state tracks findings and references to context (C), tool results
(S) and existing findings (E). Optional grounding validation uses a separate
tool-free model call before accepting a finding; it validates support from
sources, not the truth of those sources. Delegated sub-runs receive explicit
task and evidence handoffs and constrained capabilities. A delegated run
uses a temporary child scope on the same exclusive session worker. Its
evidence, model response diagnostics, delegated skills and sandbox scope
are isolated; connections, approvals, request budgets, usage accounting and
the authorized artifact registry remain shared. The coordinator bindings
are restored before validated child findings are promoted. Failure or
cancellation leaves a terminal diagnostic record without promoting findings.
The current model may still misuse legitimately granted tools, so these
mechanisms are not proof of output correctness or complete prompt-injection
protection.

See [project configuration](../configuration/workspace-project-config.md),
[evidence validation](../knowledge/evidence-source-validation.md) and
[SDK options](../interfaces/sdk.md).

## Flow execution

The Flow Runner loads a static, validated TOML definition, creates agent
instances for model steps, passes declared data between steps and supports
foreach, subflows, JSON schema contracts, checkpoints, retries, conditional
steps and deterministic operations. The caller may select a fixed trusted Flow
Root independently of the workspace. Static orchestration resources resolve
against that root; project context, declared outputs and checkpoint storage
remain workspace-bound. Root defaults, explicit workspace input files and
CLI/SDK inputs parameterize declared data fields, not static capability or
resource selection. Children share both roots and receive explicit input
mappings. Per-step tool policies can restrict
capabilities and exact mutation paths for built-in OS tools. Trusted Python
subprocess steps execute with normal OS permissions, not inside the optional
Docker sandbox. See [flow.md](../flow/flow.md), [flow-step-tool-policy.md](../flow/flow-step-tool-policy.md)
and [flow-python-script.md](../flow/flow-python-script.md).

## Model/tool loop

The production model/tool iteration is owned by Pydantic AI Core
`Agent.run()`, not by the former custom loop. The product entry
`runtime/product_phase.py::run_product_phase()` creates
a concrete `MainPhase`, `SubPhase` or `KnowledgePhase` via
`native/runtime.py::create_product_phase()`. The common `ProductPhase`
owns effect admission and the product transcript; each phase owns its tool
scope, prompt preparation and output policy. `native/phase_graph.py`
configures the graph using `AgentFactory`, `ProjectedModel`,
`PolicyToolset` (native `ExternalToolset`) and `HandleDeferredToolCalls`.
Planning uses the same graph setup but its own read-only preparation policy;
image extraction and evidence validation use isolated tool-free native graphs.

```text
ProductPhase.run()
      |
      v
Pydantic AI Agent.run()  <--> ProjectedModel -> guarded native model provider
      |
      +-- final output / validation -> product answer
      |
      +-- ExternalToolset -> HandleDeferredToolCalls
             |
             v
       resolve_effect_batch() -> dispatch_batch() -> approved effects
             |
             +-- DeferredToolResults -> native graph continues
```

The deferred resolver matches the entire native call batch before invoking its
product handler once. Only current-batch returns are collected, and the batch
is marked resolved before effects await user or backend code.
`product_phase.py` is the product batch/effect dispatcher; the canonical
product transcript, exact approvals, budgets, evidence/Knowledge selection
and source registry remain authoritative. There is no separate legacy
iteration fallback. See [DFD 1.2 and DFD 1.3](pydantic-ai-integration.md) for
the native model/provider adapter and actual effect paths.

## Tool calls and guardrails

External and built-in MCP effect calls are processed by
`agent_tool_calls.py` after native deferral and product batch matching.
Other internal effects have their dedicated product policy checks. MCP
calls undergo checks including:

```text
LLM requests tool
        |
        v
Known tool name / route?
        |
        v
Server enabled?
        |
        v
Arguments valid JSON object?
        |
        v
Arguments match inputSchema?
        |
        v
Approval required?
        |
        v
Approved?
        |
        v
session.call_tool(...)
        |
        v
Result size limit / optional compression
        |
        v
Tool message returned to model context
```

Responsibilities are intentionally separated: the native graph decides the
model/tool iteration; the product batch dispatcher controls budget and effect
ordering; the per-effect policy and backend decide **whether and how** a
requested effect may execute. The product does not treat native deferral as
permission.

## Specialized agents

### `WebContextCliAgent` (`web_context_agent.py`)

Extends `CliAgent` with explicitly loaded web contexts, the `add_web_context <url>` and `clear_web_context` local commands, insertion into the shared transient untrusted reference payload, and the local `tokens` command. Usage is attributed at the logical model-request
boundary to Main, Planning, Knowledge and delegated Sub-Runs (aggregate and
per sub-run), without counting nested requests a second time in their parent
phase. Isolated evidence validation, evidence cleanup, image extraction and
compression requests have separate sections when used. Only provider-reported
token counts are summed; unavailable reports remain explicitly incomplete.
The latest question or history reset clears the local summary; reading it and
resuming frontend tools do not. This does not change SDK session usage or
enable diagnostic logging.

URL validation/fetching is implemented by `web_context.py` and `network_policy.py`.

### `ContextFileCliAgent` (`file_context.py`)

Extends `WebContextCliAgent` with explicit local file context and host-side processing of `--context-file`, `--prompt-file`, `--output` and `--overwrite-output`.

File context is not an LLM tool call. It is validated explicitly by the host before agent execution, then included in the same transient untrusted reference payload as web, OKF and external MCP reference data.

## Model abstraction

`model.py` defines the `ModelClient` protocol:

```text
              ModelClient
               Protocol
              /        \
             /          \
    NativeOllamaClient   NativeOpenAIClient
       (OllamaModel)       (OpenAIChatModel)
                               |
                               +-- e.g. OpenRouter or other
                                   OpenAI-compatible endpoints
```

Core interface:

```python
async def chat(messages, tools, *, think=None, response_schema=None) -> dict
```

`model_factory.py` constructs the client based on `ModelConfig.provider`, checking allowed model hosts and credential variable policies. Model credentials are supplied through `api_key_env`; static `Authorization` headers in `[model.headers]` are rejected when user configuration loads. Administrator credential policy restricts the allowed **environment variable name** for a remote provider/host, not the secret value supplied by the user.

## Configuration and policy

Normal user configuration and machine policy are deliberately distinct:

```text
config.toml
    |
    v
 AppConfig
 |- ModelConfig
 |- LoggingConfig
 |- McpServerConfig[]
 +- OkfConfig

admin_config.toml
    |
    v
 AdminConfig
 |- NetworkConfig
 |- ModelCredentialRule[]
 +- McpPolicy
      +- TrustedMcpServer[]
```

User configuration mostly determines **what should be used**. Machine policy limits **what is permitted** for network destinations, external stdio launch profiles, credential sources and durable trust decisions.

The optional OKF root is an intentional exception: `mcp_servers.config.repository` (named OKF source) is user-selected, may lie outside the project workspace, and currently has no administrative root allowlist. After selection it forms a fixed read-only filesystem boundary for the internal Knowledge server. The architecture and security model treat OKF as a **separate local read boundary**, not an extension of workspace OS or an administrator-approved root list.

For HTTP MCPs, ordinary host approval via `mcp_allowed_hosts` is usually sufficient. A `TrustedMcpServer` entry is required for permanent auto-approvals or explicitly privileged instructions. External stdio MCPs always require `TrustedMcpServer` because launching them entails local process execution.

Configuration layers interact when constructing `ModelClient`, starting external MCP servers and checking permanent auto-approvals.

## Security boundaries

Principal trust relationships:

```text
User config ----+
                |
Admin policy ---+---> cli-agent
                |
LLM <-----------+
                |
MCP server <----+
                |
Workspace <-----+
                |
Web/file context+
```

Key assumptions:

- The LLM is **not a security boundary**.
- Web, file, OKF and unprivileged external MCP instructions are untrusted reference data.
- External MCP servers form their own trust boundary.
- Ordinary user configuration cannot extend administrative network, process launch or trust permissions.
- OKF root selection is explicitly separate: users configure the local read-only source they wish to share.
- Host-managed file access, especially built-in OS MCP, file context and output, is deterministically checked against the relevant workspace boundaries. External MCP servers are independent processes/services and their internal file or system access cannot be sandboxed to the workspace by `cli-agent`.

See [security.md](../security/security.md) and [company-deployment-checklist.md](../security/company-deployment-checklist.md).

## Mixins in the current design

`McpLifecycleMixin` and `ConversationMixin` are not generic reusable library mixins. Both are tightly coupled to `CliAgent` and access its attributes/helpers directly.

For example, they assume `self` provides `_tool_routes`, `model_client`, `history`, `logging_config` and `mcp_policy`. Python does not statically enforce this contract; missing state may surface only when a method executes.

These mixins are best understood as extracted partial implementations of `CliAgent`, splitting responsibilities and file size. If coupling grows substantially, explicit composition (`CliAgent` with an independent `McpManager` and `AgentRunner`) could be appropriate, but is not currently required for functionality.

## Navigating the code

A useful reading order:

1. `cli.py` — entry point and wiring.
2. `agent.py` — shared state and central policy helpers.
3. `agent_conversation.py` — `ask()` orchestration.
4. `product_phase.py` — product phase runner and effect dispatch.
5. `agent_mcp.py` — MCP lifecycle/tool registration.
6. `agent_tool_calls.py` — concrete tool execution and guards.
7. `web_context_agent.py` and `file_context.py` — specialized context.
8. `model.py`, `model_factory.py` and provider clients — model access.

Supporting modules such as `network_policy.py`, `mcp_limits.py`, `mcp_contracts.py`, `filesystem_security.py` and `agent_knowledge*.py` implement specialized validation, security and knowledge logic.

## Agent class composition (detail)

```text
                         CLI
                          |
            User Config --+-- Admin Policy
                          |
                          v
               ContextFileCliAgent
                          |
                WebContextCliAgent
                          |
                      CliAgent
                    /          \
          MCP Lifecycle      Conversation
                |                 |
                |                 v
                |          run_product_phase()
                |                 |
                +--------> process_tool_calls()
                                  |
                                  v
                            MCP session.call_tool()

                        ModelClient
                       /           \
                  Ollama          OpenAI
                                (e.g. OpenRouter)
```

The architecture separates state management, MCP lifecycle, conversation orchestration, the agent loop, tool dispatch and concrete context/provider features, though parts are currently implemented using tightly coupled mixins.
