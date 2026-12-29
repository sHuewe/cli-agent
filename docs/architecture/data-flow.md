# Data flows, storage and trust boundaries

This document describes the local runtime and supported optional capabilities.
For the v1.2 native engine, see the [Pydantic AI component map and detailed
DFDs 1.1–1.4](pydantic-ai-integration.md).
It is an architecture and review aid, not a certification or a claim that
every optional component is approved for a particular organization. Select
the deployed configuration and release before assessing individual flows.

Solid arrows represent logical data transfer, dashed arrows control/configuration.
Bidirectional links represent request/response or read/write where granted;
they do not imply unrestricted access. The managed application boundary is
not an OS sandbox. Remote services, host subprocesses, trusted extensions,
SDK host applications and the optional container have separate trust models.

## DFD 0 — System context

```mermaid
flowchart LR
    U["User"] <--> I["CLI / local browser UI / Agent API"]
    O["Administrator"] -.-> P["Machine-wide admin policy"]
    A["Trusted Python application"] <--> SDK["Python SDK"]
    subgraph W["Local workstation"]
        I <--> R["Agent runtime / Pydantic AI graph"]
        F["Flow Runner"] <--> R
        P -.-> I
        P -.-> F
        SDK <--> R
        R <--> WS[("Workspace / local Knowledge")]
        R <--> ST[("Session / diagnostic / artifact stores")]
        R <--> MC["Local stdio MCP process"]
        R <--> SB["Optional Docker sandbox"]
        R --> T["Optional loopback OTLP telemetry collector"]
        R --> AUD["Security audit metadata (admin enabled)"]
        AUD --> STDERR["JSONL on stderr"]
        P -.->|"Telemetry capability grant"| R
    end
    R <-->|"Model request / response"| L["Approved LLM endpoint"]
    R <-->|"JSON-RPC over HTTP(S)"| M["Approved HTTP MCP host"]
    R <-->|"Reference retrieval"| H["Approved web / embedding services"]
    R <-->|"Explicit snapshots and outputs over HTTPS"| RS["Admin-selected remote sandbox executor"]
    R <-->|"Text delegation / approved peer"| A2A["Configured A2A peer"]
    AUD -->|"Optional admin-only OTLP/HTTPS export"| AC["Remote security log collector"]
```

Model, HTTP MCP, A2A and web policies are distinct. The guarded native
Pydantic AI model provider (httpx2), HTTP MCP, web/Confluence and embedding
requests use the product TLS 1.2+
context with certificate and hostname verification when using HTTPS.
Approved loopback HTTP remains unchanged. Third-party components, local
IPC and optional OTLP/gRPC telemetry require their own transport review. The SDK's host application selects its policy; it is not constrained
by the managed entry-point policy simply because it uses the same runtime.
A remote service may itself retain or forward data outside the runtime's
control.

## DFD 1 — Agent runtime

```mermaid
flowchart TD
    U["Original user request"] --> PRE["Product request preparation<br/>optional native Image Extraction, Planning or initial Knowledge"]
    PRE <-->|"focused or initial retrieval"| K["Native Knowledge Agent<br/>when enabled"]
    K <--> B["Product OKF / vector Knowledge backend"]
    PRE --> C["Product context and plan handoff"]
    X["Explicit file / web / SDK context"] --> C
    Q["Skill instructions rendered with Harness Skills"] --> C
    C --> L["Native Main Agent.run()"]
    L <-->|"inference context / response"| M["Guarded native model provider"]
    L --> F["Native deferred tool requests"]
    F --> G["Product batch, validation and approval"]
    A["Policy / effective grants"] -.-> G
    G --> T["Enabled tools / MCP / sandbox"]
    T -->|"deferred tool results"| L
    L <--> E["Product plan / Evidence / source registry"]
    E <-->|"optional tool-free grounding check"| EV["Native Evidence Validation Agent"]
    L <-->|"bounded reentry"| K
    L <--> S["Bounded native child Agents"]
    S <--> E
    L --> R["Final response"]
    R --> H["Raw text dialogue history"]
    U --> H
```

This overview shows logical paths, not unconditional phase execution.
Image Extraction runs first only for enabled image input. With Planning
enabled, the preparation Agent requests focused Knowledge as needed; the
separate initial Knowledge path is used when Planning is disabled and
Knowledge is enabled. Knowledge preparation has restricted tools and a separate
budget. Evidence validation sends the proposed finding, cited available source
snapshots, lineage metadata and bounded ancestor previews, and active skill instructions to the configured model. An isolated validator can request one bounded expansion of offered previews. It does not
prove source correctness. Reference payloads are transient dialogue context,
but evidence and explicit snapshots can retain source data. Source references
and sub-run handoffs are not additional privileges.

For native/extended/product component ownership, actual graph, provider and
tool effect paths, and standalone reusable capabilities, see the
[expanded DFDs 1.1–1.4 and component inventory](pydantic-ai-integration.md).

## DFD 2 — Flow execution

```mermaid
flowchart TD
    U["Trusted flow author / operator"]
    subgraph FR["Fixed trusted Flow Root (workspace by default)"]
        F[("Flow TOML, subflows, prompts, schemas, scripts")]
    end
    subgraph WS["Fixed project workspace"]
        I[("Explicit TOML / JSON input file")]
        D[("Project data and reference files")]
        C[("Declared outputs and ordinary JSON checkpoints")]
        K[(".cli-agent/flow-checkpoints/")]
    end
    U -.->|"Select roots and flow"| V["Validation / orchestration"]
    F -->|"Static definitions and defaults"| V
    U -->|"Explicit CLI / SDK inputs"| V
    I -->|"Input overrides"| V
    A["Machine-wide admin policy and static step grants"] -.-> V
    G["Selected agent configuration"] -.-> V
    C -->|"Run-start checkpoints"| V
    K -->|"Validated compact completion records"| V
    V --> R["Model step / foreach / child flow<br/>native Agent graph for model calls"]
    R <-->|"Inference / permitted MCP calls"| M["Approved model and granted tools"]
    R <-->|"Granted built-in OS access"| D
    D -->|"Declared file context"| V
    V --> J["Deterministic JSON / filesystem operations"]
    V --> P["Trusted Python subprocess (cwd = workspace)"]
    V --> S["Authorized native Skill sandbox step"]
    D -->|"Declared reads"| J
    V -->|"Declared input envelope"| P
    R --> O["Validated declared output"]
    J --> O
    P --> O
    S --> O
    O --> C
    O --> V
    V -->|"Compact completion record"| K
```

The operator selects both roots before execution; all nested flows share
them. The Flow Root is a trusted definition source, not a second OS MCP
workspace or a writable runner output destination. It may coincide with
the workspace; in that case declared resources remain protected from
built-in OS mutations. The runner resolves static resources against the
Flow Root and project context, outputs and checkpoints against the workspace.
Configuration selection keeps its existing rules (relative to the declaring
TOML when explicit). Input precedence is root defaults, explicit input file,
then CLI overrides; SDK inputs override defaults. Child flows receive
explicit mappings only. Typed data and earlier outputs can drive permitted
iterations and variables but cannot select new roots, static script paths,
interpreters or tool grants.

Trusted Python subprocesses run with ordinary host permissions and workspace
as cwd; the diagram describes the runner-managed data flow, not containment
of arbitrary host code or external services. Ordinary JSON checkpoints
retain the run-start validation rules and do not establish freshness after
input or source changes. Compact completion records additionally bind the
external Flow Root and effective root invocation inputs; they do not prove
transactional side effects or source freshness. See [reusable flows](../flow/flow.md#reusable-flow-definitions).

## DFD 3 — Security and trust boundaries

```mermaid
flowchart TD
    P["Protected admin configuration"] -.-> N["Model / MCP / A2A / web policy checks"]
    P -.-> E["External stdio launch profiles"]
    P -.-> S["Sandbox runtime authorization"]
    U["User and project configuration"] -.-> G["Effective capability selection"]
    G -.-> T["Product batch / tool dispatch / approvals"]
    L["Untrusted LLM output"] --> F["Native toolset / deferred requests"]
    F --> T
    T --> W["Built-in workspace tools<br/>protected Harness FileSystem + product tools"]
    W <--> D[("Contained workspace")]
    T --> E
    E <--> M["Trusted local MCP process"]
    T --> N
    N <--> R["Approved network services"]
    T --> S
    S <--> B["Local Docker / explicit data transfer"]
    S <-->|"HTTPS even with guest networking disabled"| RS["Remote executor (trusted deployment)"]
    H["OS / enterprise egress policy"] -.-> R
    H -.-> M
    H -.-> B
    H -.-> RS
```

Pydantic AI manages graph iteration and deferral, not the administrative
policy or a filesystem/container security boundary. See [DFD 1.3](pydantic-ai-integration.md#dfd-13--tool-execution-native-deferral-product-authorization-and-effects).
No generic host shell is offered by the core agent. A sandbox is optional,
offline by default and uses explicit data transfer rather than workspace
mounts. Installed scripts of specifically authorized network-enabled
Skills can use bridge networking; ordinary host allowlists do not govern
their container traffic. External stdio MCPs and Flow Python scripts run
with host permissions. An approved HTTP MCP is a separate service, not
part of the local workspace security boundary. Model and prompt instructions
cannot grant permissions. They can still influence the use of already
granted capabilities.

### DFD 3.1 — Sandbox transport versus guest networking

```mermaid
flowchart TD
    A["Admin sandbox policy: backend, runtime, network grants"] -.-> T["Product validation and tool dispatch"]
    U["User approval for network-enabled installed Skill"] -.-> T
    I["Explicit inputs / generated code / installed Skill snapshot"] --> T
    T <-->|"Bounded TAR and logs/outputs"| L["Local Docker executor (Linux / Windows / WSL)"]
    T <-->|"Bounded authenticated HTTPS JSON; even for offline code"| R["Remote executor (separate trusted service)"]
    subgraph Local["Local execution boundary"]
        L <--> LG["Container: no workspace mounts"]
    end
    subgraph Remote["Remote execution boundary (operator must verify)"]
        R <--> RG["Guest: isolation enforced by executor"]
    end
    LG -.->|"Only network-enabled installed Skills"| N["Guest network / external egress controls"]
    RG -.->|"Only network-enabled installed Skills"| N
    T --> O["Validated output bytes / registered artifacts"]
```

| Mode | Transfer outside the local host | Guest network |
| --- | --- | --- |
| Local offline | No remote executor transport | Disabled |
| Local online | No remote executor transport; approved script can transmit data | Explicit installed Skill grant and normal tool approval |
| Remote offline | Explicit files/code or the selected Skill snapshot go to the configured endpoint | Executor must enforce disabled networking |
| Remote online | Same HTTPS transport; approved script can also transmit data | Explicit installed Skill grant and normal tool approval; executor enforces its profile |

Remote sandbox configuration is an administrative **data-disclosure grant**
and is independent of the guest networking flag. Inputs can include
explicit workspace snapshots and registered MCP result bytes that were not
shown to the model, plus the selected Skill's complete permitted tree.
The Core authenticates the fixed HTTPS endpoint using the configured CA
and bearer token and bounds/validates responses. TLS does not establish
server-side isolation, data retention, deletion, tenant separation or egress
behavior. Those must be verified by the operator before enabling the remote
backend for the relevant data classes. Guest networking approval does not
approve or replace this separate administrative transport grant. Generated
code remains offline regardless of the backend. See [Sandbox](../security/sandbox.md#external-sandbox-executors-https-v1).

## DFD 4 — Data storage and lifecycle

```mermaid
flowchart TD
    U["User / API client"]
    subgraph RAM["Process memory (volatile)"]
        R["Agent runtime"]
        M[("Dialogue, working context, plan, evidence")]
        B[("Registered sandbox output bytes")]
        P["Session-scoped download registrations"]
        F["Flow Runner"]
        R <--> M
        R <--> B
        R --> P
        F <--> R
    end
    subgraph WS["Workspace filesystem"]
        S[(".cli-agent/sessions/ID/session.json")]
        DBG[(".cli-agent/traces/ JSONL diagnostics")]
        A[(".cli-agent/mcp-data-ID/")]
        W[("User files and explicit output paths<br/>+ optional .ai-meta.json")]
        C[(".cli-agent/flow-checkpoints/")]
    end
    subgraph APP["Application filesystem (default outside workspace)"]
        L[("Configured per-process log files")]
    end
    U -->|Explicit save or restore request| R
    R <-->|Save and restore dialogue and evidence| S
    R -->|"Admin grant + explicit debug opt-in"| DBG
    R <--> A
    R <--> W
    F <-->|Step outputs and ordinary checkpoints| W
    F <-->|Compact completion records| C
    R --> L
    F --> L
    A -->|Registered file bytes| P
    B -->|Registered memory bytes| P
    P -->|Authorized HTTP download| U
    R -->|Optional operational metadata| T["Loopback OTLP collector"]
    F -->|Optional operational metadata| T
    R -->|"Admin-enabled, metadata only"| AUD["Sanitized security audit records"]
    AUD --> STDERR["JSONL on stderr"]
    AUD -->|"Optional OTLP/HTTPS"| AC["Remote audit collector"]
```

The diagram separates physical storage locations from the logical lifetime
of a task. Configuration and existing input sources (including OKF and
vector indexes) are covered by DFD 0/1 and the inventory; the focus here
is data generated or retained during execution.

Saved sessions also have a separate bounded `metadata.json` cache containing
only list metadata and transcript freshness markers. Listing reads at most
4 KiB per metadata/header read and processes at most 1,000 directory entries
(with one extra probe for truncation); old snapshots without a cache are
listed from their bounded metadata prefix.

| Store | Data and lifetime |
| --- | --- |
| Agent memory | Dialogue, working context, active plan, evidence and source registry. Not automatically a saved session. |
| Saved session | Explicit API/UI save to `.cli-agent/sessions/<id>/session.json`. Contains dialogue, UI history, evidence registry and snapshots of sources referenced by findings. Restore does not reinstate the active plan, approvals, MCP connections or temporary artifacts. Files remain until explicitly deleted. |
| Debug trace | Optional JSONL traces under `.cli-agent/traces/`, including model-visible history, model/tool/approval data and evidence diagnostics as applicable. Admin-gated and opt-in; disabled by default; files can survive termination and contain sensitive data. |
| MCP result files | Registered results and exports under workspace `.cli-agent/mcp-data-<id>/`. Cleanup removes unchanged registered files on the applicable session/turn lifecycle; interrupted or failed cleanup can leave files behind. |
| Sandbox artifacts | Registered binary output bytes are held in the agent's in-memory artifact registry; explicit publication does not by itself write a permanent workspace file. |
| Artifact publication | A session-scoped download registration references an existing artifact. Authorized clients can download it until the next question or session close. A client-side downloaded copy is outside the runtime's lifecycle. |
| Workspace outputs and checkpoints | Explicit agent/one-shot/flow output files are persistent unless deleted or replaced. Ordinary Flow checkpoints reuse declared output files; compact completion markers are separate files under `.cli-agent/flow-checkpoints/`. Compaction can remove selected intermediate outputs. |
| Application logs | Configurable per-process log files, with rotation and inactive-process cleanup. Default directory is `%LOCALAPPDATA%/cli-agent`, `$XDG_STATE_HOME/cli-agent`, or `~/.cli-agent`, depending on the environment. Prompt, model-message, tool-call and tool-result logging are off by default. |
| Telemetry | Optional metadata sent to a loopback collector only after administrative authorization and user/project opt-in. Native Agent automatic instrumentation is disabled; collector retention and forwarding are independent of the runtime. |
| Security audit | Admin-enabled sanitized JSONL to stderr; optional independent OTLP/HTTPS remote sink. No prompts, raw arguments or model outputs in this stream, no assured delivery or tamper resistance; collector retention is operator-managed. |

The storage and publication mechanisms are documented by
[session persistence](../../src/cli_agent/interfaces/session_persistence.py),
[debug trace](../../src/cli_agent/runtime/debug_trace.py),
[MCP result artifacts](../../src/cli_agent/security/mcp_result_artifacts.py),
[artifact publication](../../src/cli_agent/platform/artifact_publication.py),
[logging](../../src/cli_agent/platform/logging_setup.py) and
[compact checkpoints](../../src/cli_agent/workflows/flow_compact_checkpoints.py).

Memory is not a secure-erasure guarantee: host paging, crash dumps and
backups are operating-system responsibilities. Local files are not an
encrypted vault. No blanket retention, cryptographic erasure or
cross-project OS isolation guarantee is provided.

## Data flow inventory

| Flow | Data | Transport / storage | Enforcement and limitations |
| --- | --- | --- | --- |
| User / UI / API to agent | Prompts, answers, approval decisions, session operations | CLI in process; local HTTP/streaming API | Loopback API security and session lifecycle; host access controls |
| Agent to LLM | System instructions, dialogue, selected context, tool definitions/results, model metadata | HTTP(S) | Model host allowlist; non-loopback HTTPS with TLS 1.2+; endpoint retention deployment-dependent |
| Agent to validation model | Finding, cited snapshots, registered source lineage, active Skill instructions | Same configured model transport | Optional, tool-free, bounded; may expose sensitive source text |
| Agent to HTTP MCP | Tool metadata, arguments, results | Streamable HTTP / JSON-RPC | Host allowlist, identity-bound privileged profiles and approvals; MCP server's own permissions independent |
| Agent to A2A peer | Delegated text request, peer responses and task metadata | HTTP(S) / A2A | Configured approved peer, host and transport policy; peer-side behavior outside the local runtime |
| Agent to stdio MCP | Tool metadata, arguments, results | Child-process stdio / JSON-RPC | Admin launch profile and environment; not a process sandbox |
| Agent to web provider | URL, response text, approved credentials where configured | HTTP(S) | Web host allowlist, redirect validation and bounded reads; untrusted context |
| Agent / indexing to embeddings | Search text or document content, vectors | Configured provider HTTP(S) | Review runtime and separate index-builder settings and host policy; local vector index contains potentially sensitive data |
| Agent to Knowledge | Selected OKF text, vector retrieval results | Local repository / Chroma index or configured service | Selected read boundary, bounded retrieval; root selection is a user disclosure decision |
| Agent to workspace | Reads, edits, generated files | Filesystem | Built-in OS containment, sensitive-path checks and effective grants |
| Agent to Skills | Installed instructions, resources and named context | Local reads / model context | Installed Skills are trusted instructions; resource access is bounded |
| Agent to local sandbox | Explicit script, code, input bytes and result artifacts | Bounded TAR / local Docker process | Admin runtime mapping, resource limits, no host workspace mounts; network-enabled installed scripts are a separate exception |
| Agent to remote sandbox | Explicit code, inputs (including registered MCP results), complete selected Skill snapshot, logs and outputs | Fixed authenticated HTTPS / bounded JSON | Admin data-disclosure grant even for offline guests; executor is separately trusted for guest isolation, egress and retention |
| Flow definitions to runner | Static TOML, subflows, prompts, system prompts, JSON Schemas and trusted script/validator sources | Selected fixed Flow Root (workspace by default) | Static path containment and link checks; trusted author/operator; no extra general OS MCP access |
| Root inputs to runner | Declared typed values and defaults | Flow TOML, explicit workspace-local TOML/JSON file, CLI or SDK | Bounded JSON-compatible values; explicit child mappings; no dynamic resource or capability selection |
| Flow to Python subprocess | Declared JSON inputs, outputs, diagnostics | Stdin/stdout/stderr | Static fingerprinted script/interpreter, timeout; normal OS rights, imports not fingerprinted |
| Flow to checkpoints | Declared JSON outputs and compact completion records | Workspace filesystem | Run-start validation; ordinary checkpoints do not prove freshness; compact identity includes external root and effective root inputs; persistent |
| Agent to explicit session snapshot | Dialogue, evidence, referenced source payloads | Workspace `.cli-agent/sessions` | Explicit API save; bounded/validated format; not an encrypted vault |
| Agent to logs/debug trace | Diagnostics; optional model and tool content | Local files | Content-bearing traces disabled by default and admin-gated; OS access and retention remain operator tasks |
| Agent to security log / remote sink | Bounded policy, event/outcome, correlation and optional identifier hash metadata | stderr JSONL / admin-only OTLP/HTTPS | Independent of telemetry; no raw content; delivery, coverage, integrity and retention limitations in [security audit](../security/security-audit.md) |
| Agent to artifact store | MCP result/export data and sandbox output bytes | Workspace `.cli-agent/mcp-data-<id>/` or in-memory binary registry | Registered artifacts and bounded transfers; cleanup can be incomplete |
| Artifact publication to API/UI client | Registered artifact bytes and download metadata | Session-scoped authorized HTTP download | Publication does not create permanent workspace storage; downloaded copies are managed by the client |
| Agent to OTLP collector | Operational metadata, names, duration, status, token counts | Optional loopback OTLP/gRPC | Admin grant AND user/project opt-in, separate extra; disabled before exporter initialization; collector forwarding outside runtime control |
| SDK host application | Prompts, callbacks, traces, tools, returned artifacts | In-process Python | Host application is trusted; its network, storage and custom code are outside managed CLI policy |

## Deployment review

Document exact approved service endpoints, authentication, TLS settings,
runtime extras, SDK/Flow use, MCP versions, Skill roots, container images,
egress controls, data classifications, retention and responsible owners.
See [security.md](../security/security.md), [deployment.md](../security/deployment.md),
[company-deployment-checklist.md](../security/company-deployment-checklist.md) and
[security-controls.md](../security/security-controls.md).

### Explicit output provenance metadata

If AI output labeling is enabled, host-side output persistence also writes an adjacent `.ai-meta.json` containing configured model/provider IDs, software version, UTC timestamp and a hash of the stored bytes. Inline mode additionally marks MD/TXT text exports; the model reply and JSON contracts remain unchanged. The companion stays inside the workspace and follows explicit model output/compact checkpoint retention. It contains no prompts, endpoints or credentials by design and is not tamper-proof. See [AI output labeling](../security/output-labels.md).
