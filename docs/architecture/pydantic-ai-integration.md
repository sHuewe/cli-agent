# Pydantic AI integration — runtime components and detailed data flows

**Scope:** cli-agent v1.2.0 implementation after the native provider cleanup
(#390), using **Pydantic AI 2.82.0** and **Pydantic AI Harness 0.82.0** as pinned
in [pyproject.toml](../../pyproject.toml). This is an implementation map, not a
migration plan or a claim that upstream defaults provide cli-agent's security
guarantees.

This document extends [DFD 1 — Agent runtime](data-flow.md#dfd-1--agent-runtime)
and [DFD 3 — Security and trust boundaries](data-flow.md#dfd-3--security-and-trust-boundaries).
It also distinguishes managed product execution from components that can be
used in an ordinary Pydantic AI project.

## How to read the diagrams

| Label | Ownership |
| --- | --- |
| **Core** (blue) | Pydantic AI graph, models, messages, toolsets or capability APIs |
| **Harness** (green) | Pydantic AI Harness implementation |
| **Extension** (amber) | cli-agent code using a public Pydantic AI extension interface or adapting native functionality |
| **Product** (gray) | cli-agent policy, orchestration, state or backend |
| **External** (purple) | Provider, process, service or host/container resource |

A solid arrow denotes a logical data or request/result path; a dashed arrow denotes
control/configuration or a policy check. A node labeled **Extension** remains
cli-agent code even when it runs inside a native Agent. The diagrams simplify
call stacks; a boundary is not a security guarantee. For actual deployment
boundaries, follow the [DFD inventory](data-flow.md#data-flow-inventory).

## DFD 1.1 — One user request: phases and shared product state

```mermaid
flowchart TD
    ENTRY["Product: CLI / UI / API / SDK / Flow / A2A"]:::product --> ASK["Product: ConversationMixin.ask()"]:::product
    ASK --> IMG{"New images?"}
    IMG -->|yes, Vision enabled| EX["Core: separate tool-free Agent.run<br/>Image Extraction"]:::core
    EX --> OBS["Product: bounded text observations<br/>and image references"]:::product
    IMG -->|no| PRE{"Planning enabled?"}
    IMG -->|yes, Vision disabled| DENY["Product: reject image input"]:::product
    OBS --> PRE
    PRE -->|yes| PLAN["Core: separate Agent.run<br/>Planning"]:::core
    PLAN <-->|focused read-only research| K["Core: Agent.run<br/>Knowledge"]:::core
    PRE -->|no, Knowledge enabled| K
    PLAN --> HAND["Product: validated plan / context handoff"]:::product
    K -->|initial retrieval when no Planning| HAND
    PRE -->|no Knowledge| HAND
    HAND --> MAIN["Core: Agent.run<br/>Main"]:::core
    MAIN <-->|bounded reentry| K
    MAIN <-->|selected task / skills / evidence| CHILD["Core: separate Agent.run<br/>Sub-run"]:::core
    MAIN <-->|findings / source references| STATE[("Product: plan, source registry,<br/>text history / EvidenceSession")]:::product
    CHILD <--> STATE
    CHILD <-->|permitted research| K
    STATE <-->|optional tool-free check| VALID["Core: separate Agent.run<br/>Evidence Validation"]:::core
    K <-->|selected content| RET["Product: OKF repository / vector retrieval"]:::product
    MAIN --> OUT["Product: final answer, events,<br/>explicit output / session handling"]:::product
    classDef core fill:#dbeafe,stroke:#2563eb,color:#172554
    classDef product fill:#f1f5f9,stroke:#64748b,color:#0f172a
```

All entry points converge on the product session. **Pydantic AI owns each
model/tool graph; cli-agent owns the orchestration between graphs.** There is
no second production model/tool loop or engine selection switch.

- Image extraction is optional and precedes Planning/Knowledge. Native
  `BinaryContent` carries validated PNG/JPEG attachments to the selected Vision
  provider. The bounded image archive and text observations are product state;
  ordinary subsequent phase history contains text, not the original image
  bytes. Explicit re-extraction can use an authorized archived image.
- With Planning enabled, the planner decides whether to request focused
  Knowledge; a separate unconditional initial Knowledge run is not performed.
  With Planning disabled, the product can perform initial Knowledge retrieval.
- Planning may make focused Knowledge requests and return its structured
  decision; it does not receive an informational Main/worker tool catalog.
  Knowledge has its scoped retrieval tools, bounded calls/recovery and
  selected-source contract. Main and delegated work use their own effective
  scopes and shared product limits.
- A grounding check happens when a proposed finding is validated, not as an
  unconditional final phase after every answer. It checks support from selected
  source snapshots, not the truth of the sources or the absence of hallucination.
- The product owns canonical dialogue, source references, evidence persistence
  and UI/SDK events. Native graph messages are run-local; they are not a second
  persisted session. Deterministic Flow steps do not run an Agent merely because
  they belong to the same Flow.

**Code:** [conversation orchestration](../../src/cli_agent/runtime/agent_conversation.py),
[planning](../../src/cli_agent/runtime/planning.py),
[image extraction](../../src/cli_agent/runtime/image_extraction.py),
[evidence validation](../../src/cli_agent/evidence/validation.py), [product validation transport](../../src/cli_agent/native/evidence.py),
[sub-run orchestration](../../src/cli_agent/state/sub_runs.py),
[delegated Evidence handoff](../../src/cli_agent/state/sub_run_evidence.py),
[child state scope](../../src/cli_agent/runtime/sub_run_scope.py).

## DFD 1.2 — Native graph, model adapter and network request

This is the productive Main/Knowledge/Sub-run path in more detail.
Planning uses the same model projection, factory and live `PolicyToolset`
(native `ExternalToolset`) with its own restricted preparation handler; the
tool-free phases use `IsolatedPhaseModel`.

```mermaid
flowchart TD
    OWNER["Product: session, phase scope,<br/>approved tool catalog, canonical history"]:::product
    OWNER --> PHASE["Extension: ProductPhase.run() / AgentFactory"]:::extension
    PHASE --> GRAPH["Core: Agent.run()<br/>UsageLimits / output_validator / ModelRetry"]:::core
    GRAPH <-->|native ModelRequest / ModelResponse| PROJ["Extension: ProjectedModel : Model"]:::extension
    OWNER -->|authorized history / native EvidenceCapability projection| PROJ
    PROJ <-->|native messages / ToolDefinition| CHAT["Extension: request_model() / request_native()<br/>NativeOpenAIClient / NativeOllamaClient"]:::extension
    CHAT <-->|native ModelRequestParameters / ModelResponse| MODEL["Core: OpenAIChatModel or OllamaModel<br/>OpenAIProvider / OllamaProvider"]:::core
    MODEL <-->|provider SDK| HTTP["Extension: AsyncOpenAI + guarded<br/>bounded httpx2 transport"]:::extension
    POLICY["Product: admin host, credential,<br/>TLS and endpoint policy"]:::product -.-> HTTP
    HTTP <-->|POST /chat/completions| LLM["External: approved /v1-compatible model endpoint"]:::external
    CHAT -->|response mapped to product format| OWNER
    GRAPH <-->|external calls / results| DEFER["Core: ExternalToolset / HandleDeferredToolCalls"]:::core
    DEFER <-->|see DFD 1.3| EFFECTS["Product: effect dispatcher"]:::product
    GRAPH --> ANSWER["Product: final answer or validated selection"]:::product
    classDef core fill:#dbeafe,stroke:#2563eb,color:#172554
    classDef extension fill:#fef3c7,stroke:#b45309,color:#451a03
    classDef product fill:#f1f5f9,stroke:#64748b,color:#0f172a
    classDef external fill:#ede9fe,stroke:#7c3aed,color:#2e1065
```

The native graph drives iteration. `ProjectedModel` subclasses Core `Model`:
it selects the effective native tool definitions and authorized model-visible
history. The shared `native/model_io.py` boundary sends native
`ModelMessage`, `ToolDefinition` and `ModelRequestParameters` directly to
the configured guarded provider (including request-only retry policy).
Provider responses are native `ModelResponse` objects. Product admission
records the original raw calls in the existing transcript, assigns IDs,
and validates/reserves the batch before native effects can run. No
dictionary-to-native-to-dictionary transport loop is needed. A chat-only
injected SDK `ModelClient` is adapted at that boundary, and diagnostic
JSON views are produced without changing the saved session format.
The graph is not directly given unrestricted provider credentials or the
entire raw user history.

The normal factory selects `NativeOpenAIClient` or `NativeOllamaClient`.
Both use native model/provider classes and guarded HTTP; Ollama chat/Vision
requires its OpenAI-compatible `/v1` base URL. There is no old direct OpenAI,
Ollama or standalone Vision HTTP fallback. Embeddings are separate, not
Pydantic AI chat.

The transport checks the configured origin **and endpoint path**, enforces the
administrative TLS/credential policy, disables redirects, proxy/environment
credentials and automatic SDK retries, and bounds response bytes. Product
`RetryingModelClient` retries eligible failed requests, not completed tools.
Pydantic AI request limits and product tool/Knowledge budgets are complementary;
the session context-length guard is not a server context-window setting.
Managed Planning, Knowledge and Sub-run graphs use their existing typed phase
contracts as `ToolOutput` (`final_result`) by default, configurable independently
as `PromptedOutput` or `NativeOutput` through the corresponding agent phase's
`output_mode`. The output tool definition is sent as
an output tool, not through `PolicyToolset` or effect admission. A mixed
output/effect response cannot terminate the phase: only the effect calls
continue through existing policy; the model must submit its result separately.
Multiple output calls without effects are all rejected and consume the native
output retry budget; no candidate is selected implicitly. For structured text
modes the same graph and validators process JSON text. The host projects the
schema into the actual system prompt; native mode also forwards the provider
response schema and prompted mode may use provider JSON-object mode. Neither
mode adds an effect tool. When text and effect calls are co-emitted, only
the authorized effect calls proceed, not the text result.
Output calls and retry feedback are not executable tools, approval requests,
effect-budget entries or Evidence sources. Native schema validation and retries
complement the product's authoritative plan, issued Knowledge-reference and
new Sub-run Evidence-ID checks. Planning allows three output-only repairs.
If the managed sub-run exhausts its output retries (or its legacy output-format
repairs), the host can return a low-confidence partial handoff with up to 16 new
findings that already have `validation_status=supported`. No rejected summary,
inherited or unvalidated evidence is promoted by this recovery path. It uses
the normal evidence-transfer budget and provenance checks and does not complete
a plan step. With no supported findings, other runtime failures, cancellation,
or a replacement/standalone SDK phase, the normal failure behavior is preserved.
Main still uses text output (including its configured Flow contract), and isolated
Evidence Validation remains tool-free with prompted structured output. Injected
SDK clients implementing only the legacy `chat()` protocol retain the text
contract; a managed native provider is not silently downgraded to text output.
The actual output-tool schema appears in phase diagnostics, not the live effect
catalog; structured text modes include the schema in the model-facing system prompt.

**Code:** [AgentFactory](../../src/cli_agent/native/factory.py),
[common product phase lifecycle and admission](../../src/cli_agent/native/runtime.py),
[shared graph and ProjectedModel](../../src/cli_agent/native/phase_graph.py),
[Main/Sub conversation policies](../../src/cli_agent/native/conversation_phase.py),
[Knowledge retrieval and selection policy](../../src/cli_agent/native/generic_knowledge_phase.py),
[Planning preparation policy](../../src/cli_agent/runtime/planning.py),
[live external PolicyToolset](../../src/cli_agent/native/toolsets.py),
[model factory](../../src/cli_agent/models/model_factory.py),
[native model exchange](../../src/cli_agent/native/model_io.py),
[native provider](../../src/cli_agent/native/provider.py),
[tool-free phase adapter](../../src/cli_agent/native/isolated_phase.py).

## DFD 1.3 — Tool execution: native deferral, product authorization and effects

A model tool request is untrusted. A native toolset declares what the graph can
ask for; it is not the final authority to execute an effect.

```mermaid
flowchart TD
    GRAPH["Core: Agent.run() / ToolCallPart"]:::core
    GRAPH --> SET["Extension: PolicyToolset<br/>(ExternalToolset)"]:::extension
    SET --> HANDLE["Core: HandleDeferredToolCalls<br/>DeferredToolRequests"]:::core
    HANDLE --> MATCH["Extension: resolve_effect_batch()<br/>exact accepted/rejected IDs and names"]:::extension
    MATCH --> BUDGET["Product: dispatch_batch()<br/>batch budget and effect ordering"]:::product
    POLICY["Product: effective grants,<br/>schemas, approvals, Flow scope"]:::product -.-> BUDGET
    POLICY -.-> AUTH
    BUDGET --> AUTH["Product: process_tool_calls / internal policy<br/>validate and approve applicable calls"]:::product
    USER["Product: CLI / UI / SDK approval broker"]:::product <-->|when required| AUTH
    AUTH -->|denied / invalid| RESULT["Product: bounded result or denial;<br/>source, artifact and audit handling"]:::product
    AUTH -->|direct pure calculator| CALC["Core: FunctionToolset<br/>bounded arithmetic"]:::core
    AUTH -->|built-in or external MCP| RAW["Extension: NativeMCPSession<br/>raw call; prior discovery required<br/>server__tool public namespace"]:::extension
    MCP["Core: MCPToolset lifecycle / discovery<br/>on authorized transport"]:::core <-->|lifecycle and discovery| REMOTE["External: MCP server"]:::external
    MCP -.->|discovered names / existing session| RAW
    MCP <-->|guarded stdio| WORKER["Product workers: OS / Data / OKF<br/>native FunctionToolset exported via MCP"]:::product
    RAW <-->|raw SDK call / result| REMOTE
    RAW <-->|raw SDK call / result| WORKER
    WORKER --> FS["Harness: FileSystem algorithms<br/>read_file / write_file / edit_file / create_directory"]:::harness
    FS <--> WS["Extension: ProtectedWorkspaceBackend<br/>via SecureFileSystem"]:::extension
    WS <--> DISK[("Product: scoped Workspace policy<br/>and host files")]:::product
    WORKER --> SPECIAL["Product: compatible listing / document read<br/>specialized OS / Data / OKF operations"]:::product
    AUTH -->|permitted sandbox / skill script| SANDBOX["Product: SandboxExecutor<br/>shared native program helpers"]:::product
    SANDBOX <--> CONTAINER["External: disposable Docker container"]:::external
    AUTH -->|other product / A2A / frontend| OTHER["Product: planning, knowledge,<br/>delegation, A2A, AG-UI"]:::product
    SPECIAL <--> DISK
    CALC --> RESULT
    RAW --> RESULT
    SANDBOX --> RESULT
    OTHER --> RESULT
    RESULT --> RET["Core: DeferredToolResults"]:::core
    RET --> GRAPH
    classDef core fill:#dbeafe,stroke:#2563eb,color:#172554
    classDef harness fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef extension fill:#fef3c7,stroke:#b45309,color:#451a03
    classDef product fill:#f1f5f9,stroke:#64748b,color:#0f172a
    classDef external fill:#ede9fe,stroke:#7c3aed,color:#2e1065
```

**Deferral is not approval.** The product checks/reserves the model's batch
before effects; the deferred hook checks exact identities and rejects unknown
or changed requests. The existing per-effect checks still enforce schema,
route, enabled server, Flow scope and applicable approval. A denied effect
does not run. In the managed product, `DeferredToolResults` delivers results
or denials to the native graph; AG-UI frontend handoffs use the product's
interrupt/resume mechanism (backend effects precede frontend handoff).
Preparation uses the same native deferred path and strict identity resolver,
with its explicitly limited read-only dispatcher. Each authorized batch is
dispatched once, not once per graph callback. Replays in the same batch fail
closed; results come from the current batch, not a scan of session history.

**Argument trust contract:** `ProjectedModel` provides a detached projection
for the native graph; its tool arguments are not authoritative for schema
validation, approval or effects. The product retains the original provider
call and binds execution to its exact assigned ID and tool name (including in
Preparation). Only a JSON object or an already-decoded object is accepted;
missing, empty non-object, malformed and ambiguous JSON arguments are rejected
without approval, backend execution or frontend handoff. An empty object
is valid, but the graph's empty-object placeholder for an invalid envelope
never authorizes a call. Product schema and effect-specific policies are
applied to the original arguments, not to values transformed by the graph.

**Filesystem:** the OS MCP subprocess invokes Harness FileSystem algorithms
through `SecureFileSystem`. Its `ProtectedWorkspaceBackend` structurally
implements Core workspace/filesystem/realpath interfaces with virtual
`/workspace`, not a host absolute path. It exposes no command capability.
The original path spelling, scoped read/write/mkdir/edit grants, exclusions,
protected files and link checks remain in product policy. Bounded text reads
use verified descriptors/handles (POSIX and Windows); writes and metadata
retain the documented concurrent-mutation limitations. The native algorithm
is not an OS sandbox. Product search, find, metadata, PDF/large ranged
reads and copy/move/delete retain their separate contracts.

**MCP:** for built-in workers and external servers, Core `MCPToolset` owns lifecycle/discovery
through `BoundedMCPClient` and `GuardedStreams`. The product authorizes
stdio launch/HTTP transport before connection and checks catalog/contract
hash/schema. Actual product invocation uses `NativeMCPSession.call_tool()`
on the discovered raw MCP session, preserving `structuredContent`, `isError`
and `_meta` instead of native model-result mapping. All MCP effects deliberately use the raw discovered session rather than Core's
`MCPToolset.call_tool()` model-result mapping. Managed dependency wire
diagnostics and child stderr are discarded independently from product audit
events; same-session SSE recovery may retrieve an existing result without
replaying the tool POST. See [MCP diagnostics and SSE resumption](../mcp/mcp-diagnostics-and-resumption.md).

**Built-in toolsets:** OS, Data and OKF register one native `FunctionToolset`
each and export the same functions to their guarded subprocess workers. Only
the pure, workspace-free Data calculator executes directly in-process through
the product broker. The worker environment and independent lifecycle are
retained for untrusted file parsing and larger workloads. See
[native built-in toolsets](../mcp/native-builtin-toolsets.md).

**Sandbox and Skills:** selected snapshots feed Harness Skills
(`Skills.load()` and `Skill.render()`; see DFD 1.4). Resource authorization,
script bindings and input/output registration belong to the product. Generated
code uses shared native `generated_program()`/`interpreter_argv()` helpers
and the existing hardened executor, never generic host Shell or a persistent
Harness Docker workspace. Generated code is offline; specially authorized
installed network-enabled scripts have their separate approval/runtime policy.
An approved tool, external MCP, SDK host or container is not automatically
contained by the native graph.

**Code:** [deferred identity resolver](../../src/cli_agent/native/deferred.py),
[batch dispatcher](../../src/cli_agent/runtime/product_phase.py),
[effect authorization](../../src/cli_agent/runtime/agent_tool_calls.py),
[workspace extension](../../src/cli_agent/native/workspace.py),
[OS MCP](../../src/cli_agent/platform/os_mcp_server.py),
[MCP extension](../../src/cli_agent/native/mcp.py),
[MCP lifecycle](../../src/cli_agent/runtime/agent_mcp.py),
[sandbox dispatcher](../../src/cli_agent/runtime/sandbox_tools.py).

## DFD 1.4 — Reuse as native Pydantic AI capabilities

The following are directly usable from trusted Python code in an ordinary
Pydantic AI project, without creating a cli-agent session or another
distributed package. They are **not all installed as capabilities on the
managed product Agent**: the previous diagram shows the actual product path.

```mermaid
flowchart TD
    HOST["External: trusted Python application<br/>explicitly configures scopes and transport"]:::external
    HOST --> AG["Core: Agent"]:::core
    AG --> FILE["Extension: ProtectedFileSystemCapability<br/>(AbstractCapability)"]:::extension
    AG --> MCP["Extension: approved_mcp_tools()<br/>AuthorizedMCPTools (WrapperToolset)"]:::extension
    AG --> CODE["Extension: OfflineInterpreter<br/>(AbstractCapability)"]:::extension
    AG --> SS["Extension: snapshot_skills()"]:::extension
    SS --> SKILL["Harness: Skills capability<br/>load / render"]:::harness
    FILE --> AP["Core: ApprovalRequiredToolset<br/>approval for writes / MCP calls"]:::core
    MCP --> AP
    AP <-->|exact call approval or denial| HOST
    AP -->|workspace| FS["Harness: FileSystem"]:::harness
    AP -->|MCP| MS["Core: MCPToolset on authorized transport"]:::core
    FS --> W["Extension: shared ProtectedWorkspaceBackend"]:::extension
    CODE --> FT["Core: FunctionToolset"]:::core
    FT --> EXEC["Product: hardened SandboxExecutor"]:::product
    SKILL --> SNAP["Extension: immutable SkillSnapshotWorkspace"]:::extension
    PRODUCT["Product: managed role / skill policy"]:::product -.->|"authorized snapshots"| SS
    classDef core fill:#dbeafe,stroke:#2563eb,color:#172554
    classDef harness fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef extension fill:#fef3c7,stroke:#b45309,color:#451a03
    classDef product fill:#f1f5f9,stroke:#64748b,color:#0f172a
    classDef external fill:#ede9fe,stroke:#7c3aed,color:#2e1065
```

| Public component in the cli-agent distribution | Native interface and reuse |
| --- | --- |
| `SecureFileSystem.for_directory(...).capability()` | `ProtectedFileSystemCapability(AbstractCapability)` supplies fixed Core workspace, Harness toolset, read-only wrapper when appropriate, and before-run/before-tool/after-tool checks; writes require native approval. |
| `approved_mcp_tools(toolset, allowed=...)` | `AuthorizedMCPTools(WrapperToolset)` filters exact names and wraps Core `ApprovalRequiredToolset`. The application must authorize and retain the guarded connection itself. |
| `OfflineInterpreter(runtime=..., executor=...)` | `AbstractCapability` returns a native `FunctionToolset`; trusted operator chooses approved offline runtime/executor. No host paths or model-selected Docker configuration; no automatic product artifact publication. |
| `snapshot_skills(active)` | Returns native Harness `Skills` using `SkillSnapshotWorkspace` (immutable authorized markdown in virtual `/skills`). No host discovery or script authority. Managed product loads and renders these snapshots, not unrestricted skill directories. |
| `EvidenceCapability(session=..., validation_enabled=True)` | Native toolset and request hooks for plan-independent source-linked evidence, grounding checks and evidence-directed compaction. Registered directly in managed Main and Sub-run agents; only authorized tool-result transport, explicit cross-phase context, provider transport, plan state, persistence and security policy stay product-owned. [Standalone API](../knowledge/evidence-capability.md). |

For examples and detailed security contracts see
[direct use in a Pydantic AI project](v1.2.0-secure-components.md#direct-use-in-a-pydantic-ai-project).
Native approval-kind requests and `ToolApproved`/`ToolDenied` are used for
the standalone filesystem/MCP paths; the managed product deliberately uses
the external-effect batch path in DFD 1.3. Never register unrestricted parallel
tools alongside the protected ones and expect the capability to constrain them.

## Component inventory — what is actually used

| Area | Pydantic AI component | Managed product integration | Still owned by cli-agent |
| --- | --- | --- | --- |
| Model/tool iteration | Core `Agent.run`, `UsageLimits`, output validators, `ModelRetry` | Native graphs for all model-driven phases | Ordering, scopes, cross-phase budgets, canonical transcript |
| Model adaptation | Core `Model`, `ModelRequest`, `ModelResponse`, `ToolCallPart`, `ToolReturnPart`, `ToolDefinition` | `ProjectedModel`, `IsolatedPhaseModel`, shared conversion | SDK ModelClient contract, evidence visibility, trace/events, usage accounting |
| Providers | Core `OpenAIChatModel`, `OllamaModel`, provider classes, `ModelRequestParameters`, `OutputObjectDefinition` | Guarded native request; native structured response schema where selected | TLS, endpoint/credentials, byte bounds, retry policy and context guard |
| Planning | Core graph + `ExternalToolset`, deferred handler, output validator | `PolicyToolset` read-only preparation | Plan schema, research/handoff and shared budget |
| Knowledge | Core graph and deferred tools | Separate initial or on-demand graph | OKF/Chroma retrieval, source selection/grounding, navigation and fallback |
| Image Extraction / Evidence Validation | Core tool-free graph, `BinaryContent` | Isolated one-request graph | Archive, textual evidence, source references and validation/acceptance rules |
| Tool dispatch / approval | Core `ExternalToolset`, `HandleDeferredToolCalls`, `DeferredToolRequests`/`DeferredToolResults` | `PolicyToolset`, strict effect resolver | Tool identity/arguments, batch budget, approvals, exact scope, backend effects |
| Filesystem | Core workspace interfaces; Harness `FileSystem` | Secure backend and native algorithms in built-in OS MCP | Path/sensitive-file/link policy, specialized tools, platform-specific secure reads |
| MCP | Core `MCPToolset` | Built-in and external lifecycle/discovery on guarded streams | Transport and catalog policy, raw invocation/metadata |
| Built-in tools | Core `FunctionToolset` | Shared OS/Data/OKF registration; direct pure calculator; guarded MCP export for file workers | Operation-specific policy, process boundary, artifact handoff and product authorization |
| Skills | Harness `Skills` load/render | Authorized immutable snapshots | Selection, resource/binding/script permissions, context and publication |
| Sub-runs | Core separate `Agent.run` | Native child graph on selected scope | Nonrecursive delegation, evidence/skill IDs, budget, state restore |
| Sandbox / generated code | Core extension APIs for standalone interpreter | Product deferred tool uses shared code-construction helpers | Disposable container lifecycle, runtime/image/network/identity policy, artifact handling |
| Flow / UI / SDK / API / A2A | Core graph only for model-driven product calls | All enter the same product session | Entry points, Flow checkpoints and deterministic steps, callbacks, session storage, A2A transport |
| Telemetry / audit / labels | Native usage data; native auto-instrumentation **disabled** | Product-controlled integrations (below) | Administrative grants, data minimization, sinks, output provenance |

The following upstream components are deliberately **not** substituted:
Harness `Planning` (in-run checklist, not the preparation contract),
`SubAgents` (different delegation/selection contract), unrestricted
`LocalWorkspace`/Shell and persistent `DockerContainer` (different execution
and isolation contract). Native regex search/find/file-info are also not
substituted for the product's distinct bounded literal/structured tools.
Reasons and residual assumptions are in the
[component decision record](v1.2.0-secure-components.md).

## Operational data and policy boundaries

These controls do not move into upstream Pydantic AI merely because the graph
is native. See [DFD 4](data-flow.md#dfd-4--data-storage-and-lifecycle).

| Channel | Data path and control |
| --- | --- |
| Telemetry | Product spans from the phase/model/effect wrappers to optional loopback OTLP/gRPC. Admin grant **and** user/project opt-in; phase, status, duration, token usage and operational identifiers, not prompts or tool payloads. `AgentFactory` sets `instrument=False`; no automatic native instrumentation or ambient telemetry export. [Telemetry](../security/telemetry.md). |
| Security audit | Product initialization, connection, approval, rejection, dispatch/result and other covered security events → sanitized records, delivered as JSONL on stderr and independently to an optional admin-configured OTLP/HTTPS remote sink. Independent of telemetry and ordinary logging. No raw arguments, prompts, model output or credentials. Queue/delivery limits and incomplete coverage remain. [Security audit](../security/security-audit.md). |
| Debug trace | Only when administratively granted and explicitly requested; logical model/tool/approval/history records under workspace `.cli-agent/traces/`. May contain confidential content; separate from metadata-only audit/telemetry, not a wire capture. [Debug trace](../security/debug-trace.md). |
| AI output labeling | Product CLI/Flow output persistence applies the effective `minimum_ai_label` and selected mode, not the native Agent or model prompt. Inline text and adjacent `.ai-meta.json` metadata as applicable; deterministic steps/tool outputs are not automatically labeled. [Output labels](../security/output-labels.md). |
| Session persistence | The product saves explicit session snapshots, evidence and text history, and manages Flow checkpoints; native graph histories are not an independent persistent store. [Data lifecycle](data-flow.md#dfd-4--data-storage-and-lifecycle). |

The managed guarantees are bounded: an untrusted model cannot grant itself new
permissions, but can misuse already granted capabilities. A trusted SDK host,
external MCP/A2A service, installed native host script, operating system or
Docker daemon has a separate trust model. Pydantic AI is not an entitlement to
skip the product's policy checks; the documented backend and operational
assumptions still matter.

## Where to verify the implementation

- [Native product graph contracts](../../tests/contracts/test_native_runtime.py):
  spy on actual Core Agent runs and native provider requests in real SDK calls;
  assert distinct phase graphs and real tool effects.
- [Phase contracts](../../tests/contracts/test_agent_phases.py) and
  [Knowledge/delegation contracts](../../tests/contracts/test_knowledge_and_delegation.py):
  phase selection, Vision, source grounding, scope/reentry and shared budgets.
- [Reusable native components](../../tests/test_reusable_native_components.py),
  [secure native filesystem](../../tests/test_secure_native_workspace.py):
  direct native registration, native approvals, effect identity, negative
  workspace cases, immutable Skills and offline execution.
- [Provider wire tests](../../tests/test_native_provider_transport.py):
  real local HTTP contract, explicit credentials, native tool/data projection,
  bounded error responses, retry behavior and standalone Vision.
- [Network/audit contracts](../../tests/contracts/test_network_and_audit.py),
  [entry-point contracts](../../tests/contracts/test_entrypoints.py),
  [remote audit](../../tests/test_security_audit_remote.py),
  [telemetry](../../tests/test_telemetry.py) and [output labels](../../tests/test_output_labels.py):
  administrative policy and product behavior.
- [Live provider tests](../../tests/test_live_native_providers.py) are opt-in and
  require explicitly configured, installed/approved endpoints and models.
  Deterministic tests and implementation diagrams are not evidence of live
  model quality or of all deployment/security assumptions.

See [v1.2.0 integration history](v1.2.0-native-integration.md),
[release acceptance](v1.2.0-secure-components.md#security-review-and-release-gate)
and [migration guide](../configuration/v1.2.0-migration-guide.md) for the distinction between
implemented components and release gates.


## Upstream trust-contract review

See [the version-specific upstream source review](pydantic-ai-trust-contracts.md) for the installed Core/Harness and transport code paths, artifact identity limits, executable evidence and open review findings. This supplements the integration diagrams, not the administrative policy.
