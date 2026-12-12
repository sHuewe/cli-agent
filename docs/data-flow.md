# Data flows, storage and trust boundaries

This document describes the local runtime and supported optional capabilities.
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
        I <--> R["Agent runtime"]
        F["Flow Runner"] <--> R
        P -.-> I
        P -.-> F
        SDK <--> R
        R <--> WS[("Workspace / local Knowledge")]
        R <--> ST[("Session / diagnostic / artifact stores")]
        R <--> MC["Local stdio MCP process"]
        R <--> SB["Optional Docker sandbox"]
        R --> T["Optional loopback OTLP collector"]
        P -.->|"Telemetry capability grant"| R
    end
    R <-->|"Model request / response"| L["Approved LLM endpoint"]
    R <-->|"JSON-RPC over HTTP(S)"| M["Approved HTTP MCP host"]
    R <-->|"Reference retrieval"| H["Approved web / embedding services"]
```

Model, HTTP MCP and web host policies are distinct. Core HTTPX model,
HTTP MCP, web/Confluence and embedding requests use a shared TLS 1.2+
context with certificate and hostname verification when using HTTPS.
Approved loopback HTTP remains unchanged. Third-party components, local
IPC and optional OTLP/gRPC telemetry require their own transport review. The SDK's host application selects its policy; it is not constrained
by the managed entry-point policy simply because it uses the same runtime.
A remote service may itself retain or forward data outside the runtime's
control.

## DFD 1 — Agent runtime

```mermaid
flowchart TD
    U["Original user request"] --> C["Context assembly"]
    K["Selected OKF / vector Knowledge"] --> C
    X["Explicit file / web / SDK context"] --> C
    Q["Skill instructions and context"] --> C
    P["Optional adaptive preparation"] <--> K
    U --> P
    P --> C
    C --> L["Main model loop"]
    L <-->|"Inference context / response"| M["Configured LLM"]
    L --> G["Tool validation and approval"]
    A["Policy / effective grants"] -.-> G
    G --> T["Enabled tools / MCP / sandbox"]
    T --> L
    L <--> E["Plan / Evidence / source registry"]
    E <-->|"Optional tool-free grounding check"| V["Validator model call"]
    L <--> S["Bounded sub-runs"]
    S <--> E
    L --> R["Final response"]
    R --> H["Raw dialogue history"]
    U --> H
```

Knowledge preparation has restricted tools and a separate budget. Evidence
validation sends the proposed finding, cited available source snapshots
and active skill instructions to the configured model. It does not prove
source correctness. The reference payload is transient dialogue context,
but evidence and explicit snapshots can retain source data. Source
references and sub-run handoffs are not additional privileges.

## DFD 2 — Flow execution

```mermaid
flowchart TD
    U["Trusted flow author / operator"] --> F["Static TOML and input files"]
    F --> V["Validation / orchestration"]
    A["Machine policy and step grants"] -.-> V
    V <--> C[("Existing validated checkpoints")]
    V --> R["Agent step / foreach / child flow"]
    R <--> M["Model and granted tools"]
    V --> J["Deterministic JSON / filesystem operations"]
    V --> P["Trusted Python subprocess"]
    V --> S["Authorized native Skill sandbox step"]
    R --> O["Validated declared output"]
    J --> O
    P --> O
    S --> O
    O --> C
    O --> V
```

Flow configuration, prompts and declared inputs are protected from built-in
OS mutations. Data from earlier outputs can drive declared iterations and
variables, not select arbitrary script paths, interpreters or tool grants.
Python subprocess steps are host code with ordinary process permissions;
they are not equivalent to sandbox steps. Resume is based on validated
checkpoint rules, not a guarantee of transactional external side effects.

## DFD 3 — Security and trust boundaries

```mermaid
flowchart TD
    P["Protected admin configuration"] -.-> N["Model / MCP / web policy checks"]
    P -.-> E["External stdio launch profiles"]
    P -.-> S["Sandbox runtime authorization"]
    U["User and project configuration"] -.-> G["Effective capability selection"]
    G -.-> T["Tool dispatch / approvals"]
    L["Untrusted LLM output"] --> T
    T --> W["Built-in workspace tools"]
    W <--> D[("Contained workspace")]
    T --> E
    E <--> M["Trusted local MCP process"]
    T --> N
    N <--> R["Approved network services"]
    T --> S
    S <--> B["Container / explicit data transfer"]
    H["OS / enterprise egress policy"] -.-> R
    H -.-> M
    H -.-> B
```

No generic host shell is offered by the core agent. A sandbox is optional,
offline by default and uses explicit data transfer rather than workspace
mounts. Installed scripts of specifically authorized network-enabled
Skills can use bridge networking; ordinary host allowlists do not govern
their container traffic. External stdio MCPs and Flow Python scripts run
with host permissions. An approved HTTP MCP is a separate service, not
part of the local workspace security boundary. Model and prompt instructions
cannot grant permissions. They can still influence the use of already
granted capabilities.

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
        D[(".cli-agent context dump JSON files")]
        A[(".cli-agent/mcp-data-ID/")]
        W[("User files and explicit output paths")]
        C[(".cli-agent/flow-checkpoints/")]
    end
    subgraph APP["Application filesystem (default outside workspace)"]
        L[("Configured per-process log files")]
    end
    U -->|Explicit save or restore request| R
    R <-->|Save and restore dialogue and evidence| S
    R -->|Optional diagnostic dumps| D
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
```

The diagram separates physical storage locations from the logical lifetime
of a task. Configuration and existing input sources (including OKF and
vector indexes) are covered by DFD 0/1 and the inventory; the focus here
is data generated or retained during execution.

| Store | Data and lifetime |
| --- | --- |
| Agent memory | Dialogue, working context, active plan, evidence and source registry. Not automatically a saved session. |
| Saved session | Explicit API/UI save to `.cli-agent/sessions/<id>/session.json`. Contains dialogue, UI history, evidence registry and snapshots of sources referenced by findings. Restore does not reinstate the active plan, approvals, MCP connections or temporary artifacts. Files remain until explicitly deleted. |
| Context dumps | Optional JSON diagnostics in the workspace's `.cli-agent` directory, including model-visible history, working messages and evidence debug data. Disabled by default; files can survive termination. |
| MCP result files | Registered results and exports under workspace `.cli-agent/mcp-data-<id>/`. Cleanup removes unchanged registered files on the applicable session/turn lifecycle; interrupted or failed cleanup can leave files behind. |
| Sandbox artifacts | Registered binary output bytes are held in the agent's in-memory artifact registry; explicit publication does not by itself write a permanent workspace file. |
| Artifact publication | A session-scoped download registration references an existing artifact. Authorized clients can download it until the next question or session close. A client-side downloaded copy is outside the runtime's lifecycle. |
| Workspace outputs and checkpoints | Explicit agent/one-shot/flow output files are persistent unless deleted or replaced. Ordinary Flow checkpoints reuse declared output files; compact completion markers are separate files under `.cli-agent/flow-checkpoints/`. External-root or parameterized invocations additionally bind ordinary JSON outputs to typed root inputs and content fingerprints under `.cli-agent/flow-input-checkpoints/`. Compaction can remove selected intermediate outputs. |
| Application logs | Configurable per-process log files, with rotation and inactive-process cleanup. Default directory is `%LOCALAPPDATA%/cli-agent`, `$XDG_STATE_HOME/cli-agent`, or `~/.cli-agent`, depending on the environment. Prompt, model-message, tool-call and tool-result logging are off by default. |
| Telemetry | Optional metadata sent to a loopback collector only after administrative authorization and user/project opt-in. Collector retention and forwarding are independent of the runtime. |

The storage and publication mechanisms are documented by
[session persistence](../src/cli_agent/interfaces/session_persistence.py),
[context dumps](../src/cli_agent/runtime/context_dumps.py),
[MCP result artifacts](../src/cli_agent/security/mcp_result_artifacts.py),
[artifact publication](../src/cli_agent/platform/artifact_publication.py),
[logging](../src/cli_agent/platform/logging_setup.py) and
[compact checkpoints](../src/cli_agent/workflows/flow_compact_checkpoints.py).

Memory is not a secure-erasure guarantee: host paging, crash dumps and
backups are operating-system responsibilities. Local files are not an
encrypted vault. No blanket retention, cryptographic erasure or
cross-project OS isolation guarantee is provided.

## Data flow inventory

| Flow | Data | Transport / storage | Enforcement and limitations |
| --- | --- | --- | --- |
| User / UI / API to agent | Prompts, answers, approval decisions, session operations | CLI in process; local HTTP/streaming API | Loopback API security and session lifecycle; host access controls |
| Agent to LLM | System instructions, dialogue, selected context, tool definitions/results, model metadata | HTTP(S) | Model host allowlist; non-loopback HTTPS with TLS 1.2+; endpoint retention deployment-dependent |
| Agent to validation model | Finding, cited snapshots, active Skill instructions | Same configured model transport | Optional, tool-free, bounded; may expose sensitive source text |
| Agent to HTTP MCP | Tool metadata, arguments, results | Streamable HTTP / JSON-RPC | Host allowlist, identity-bound privileged profiles and approvals; MCP server's own permissions independent |
| Agent to stdio MCP | Tool metadata, arguments, results | Child-process stdio / JSON-RPC | Admin launch profile and environment; not a process sandbox |
| Agent to web provider | URL, response text, approved credentials where configured | HTTP(S) | Web host allowlist, redirect validation and bounded reads; untrusted context |
| Agent / indexing to embeddings | Search text or document content, vectors | Configured provider HTTP(S) | Review runtime and separate index-builder settings and host policy; local vector index contains potentially sensitive data |
| Agent to Knowledge | Selected OKF text, vector retrieval results | Local repository / Chroma index or configured service | Selected read boundary, bounded retrieval; root selection is a user disclosure decision |
| Agent to workspace | Reads, edits, generated files | Filesystem | Built-in OS containment, sensitive-path checks and effective grants |
| Agent to Skills | Installed instructions, resources and named context | Local reads / model context | Installed Skills are trusted instructions; resource access is bounded |
| Agent to sandbox | Explicit script, code, input bytes and result artifacts | Container transfer / local process | Admin runtime mapping, resource limits, no host workspace mounts; network-enabled installed scripts are a separate exception |
| Flow to Python subprocess | Declared JSON inputs, outputs, diagnostics | Stdin/stdout/stderr | Static fingerprinted script/interpreter, timeout; normal OS rights, imports not fingerprinted |
| Flow to checkpoints | Declared JSON or text outputs | Workspace filesystem | Output validation, path checks and checkpoint rules; persistent |
| Agent to explicit session snapshot | Dialogue, evidence, referenced source payloads | Workspace `.cli-agent/sessions` | Explicit API save; bounded/validated format; not an encrypted vault |
| Agent to logs/dumps | Diagnostics; optional model and tool content | Local files | Content logging/dumps off by default; OS access and retention remain operator tasks |
| Agent to artifact store | MCP result/export data and sandbox output bytes | Workspace `.cli-agent/mcp-data-<id>/` or in-memory binary registry | Registered artifacts and bounded transfers; cleanup can be incomplete |
| Artifact publication to API/UI client | Registered artifact bytes and download metadata | Session-scoped authorized HTTP download | Publication does not create permanent workspace storage; downloaded copies are managed by the client |
| Agent to OTLP collector | Operational metadata, names, duration, status, token counts | Optional loopback OTLP/gRPC | Admin grant AND user/project opt-in, separate extra; disabled before exporter initialization; collector forwarding outside runtime control |
| SDK host application | Prompts, callbacks, traces, tools, returned artifacts | In-process Python | Host application is trusted; its network, storage and custom code are outside managed CLI policy |

## Deployment review

Document exact approved service endpoints, authentication, TLS settings,
runtime extras, SDK/Flow use, MCP versions, Skill roots, container images,
egress controls, data classifications, retention and responsible owners.
See [security.md](security.md), [deployment.md](deployment.md),
[company-deployment-checklist.md](company-deployment-checklist.md) and
[security-controls.md](security-controls.md).
