# Changelog

All notable changes to cli-agent are documented here. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Entries describe the net changes since the previous stable release, rather than individual commits. New user-visible features, behavior changes, fixes and security changes should be recorded under `Unreleased` as part of their pull requests.

## [Unreleased]

- Remove legacy `dump_llm_context` JSON diagnostics; use the existing explicitly admin-gated JSONL debug trace instead.

### Security

- Require pypdf >=7.2.0 and <8 to address CVE-2026-150312 (excessive memory consumption during PDF CMap parsing).

### Changed

- Separate sub-run input preparation, temporary worker scope, bounded execution and Evidence promotion. Use the same isolated model-client helper for delegated runs, image extraction and Evidence validation/cleanup.

- Separate managed Main, Sub, Knowledge and Planning phase policies from shared native graph construction and product effect admission; reuse phase-specific SDK prompt and validation policies without changing public phase contracts.

### Fixed

- Preserve bounded rejected Evidence and failed plan proposals for model correction. Require current accepted Evidence references for completed plan steps when Evidence is enabled, and reject completion in the same model response as Evidence mutations. Protect referenced findings against model changes and cleanup until the task ends; the standalone capability supports optional host-managed protection.

- Honor cooperative AG-UI pause requests at safe Sub-run model boundaries; retain read-only Evidence inspection and the same delegated execution on resume.

- Restore coordinator bindings and finalize sub-run diagnostics on cancellation or model-scope setup failure; reject recursive sub-run entry at the orchestration boundary.

### Removed

- Unify managed and SDK preparation/effect dispatch on one native ExternalToolset and deferred batch path. Remove the separate Planning callback toolset and per-call replay/cache dispatcher; retain product-side approval, budget, identity checks and AG-UI handoff.

- Remove the internal legacy agent-loop import shim and JSON round trip between managed native phases and guarded Pydantic AI providers. Preserve chat-only SDK clients, external transcript and diagnostic formats, and product-side tool admission.

- Remove the obsolete internal evidence state, tool schemas, validation and cleanup paths now replaced by the shared Evidence Capability. Preserve session migration, independent product planning, and product diagnostic history.

- Remove the obsolete direct OpenAI chat client, separate standalone workspace Vision HTTP transport and their unused message/response conversions. Deprecated Vision environment configuration uses the shared native provider, including administrative TLS/credentials and a bounded response. Keep token/context limits, retry policy, telemetry, audit and AI output labeling; share the native tool-definition projection across product toolsets and provider requests.

### Added

- Reusable native Pydantic AI security components in the existing distribution: protected Workspace/FileSystem capability, strict deferred batch resolver, scoped MCP tools, offline interpreter and immutable skill snapshots; verified against real native Agent runs. Add native exact os__edit_file with per-tool approval, Flow mutation scope and Web UI diff/snapshot review.
- Harden the native text reader with the existing descriptor-based bounded read primitive. Record explicit equivalence decisions and residual security assumptions, add opt-in real-provider and SDK acceptance tests, and prepare (without publishing) 1.2.0rc1 metadata. See [component and release acceptance documentation](docs/architecture/v1.2.0-secure-components.md).


- Introduce pinned Pydantic AI Core and Harness foundation.
- Run the product Main, Planning and Knowledge phases through the native Agent graph; replace the generic legacy model/tool iteration while retaining the existing secure tool execution and trusted source backends.
- Use native OpenAI-compatible provider requests with bounded transport, credential isolation and existing policy, timeout and usage contracts.
- Add native runtime and provider wire-level evidence. Use native deferred tool execution, external MCP lifecycle, protected Harness FileSystem operations, snapshot-backed Harness Skills and separate tool-free image/evidence agents.
- Replace the old Ollama chat adapter with native OllamaModel exclusively. Migrate chat/Vision base URLs to /v1; configure the actual context window in Ollama. Support provider-bound administrative credentials and forward only the authorized credential to the built-in Vision subprocess.
- Retain the v1.1 MCP tool names and enforce the uniform `server__tool` naming convention, without aliases for intermediate development names; add `os__read_text_file` for native bounded UTF-8 reads; see the [migration guide](docs/configuration/v1.2.0-migration-guide.md). Remove disconnected capability prototypes. Remaining equivalence and release gates are documented in the [integration notes](docs/architecture/v1.2.0-native-integration.md).


Planned for v1.1.0. This release extends cli-agent from a local MCP-enabled CLI and workflow runner into a configurable, model-independent agent harness with embeddable APIs, evidence-based reasoning, isolated execution and reusable workflows. It also establishes a substantially expanded, reproducible security verification baseline.

### Added

- Add admin-gated local JSONL debug traces for CLI, Web UI/API, Flow, A2A and SDK; remove content-bearing application-log switches and gate legacy context dumps.
- Add opt-in multimodal PNG/JPEG chat attachments for Web UI, SDK and AG-UI, with a dedicated tool-free image extraction phase before Planning/Main, stable textual evidence sources, targeted re-extraction and a bounded original-image archive outside model history.
- Configure attachment extraction and workspace Vision through `[vision]` using the main model by default; optional model overrides and explicit disable take precedence over deprecated Vision environment variables.

**Agent runtime and evidence**

- Optional Evidence and Plan working state, isolated sub-runs with explicit delegation, bounded tool/knowledge budgets and session-wide source references.
- Context-linked evidence: cite original user messages, file/web/knowledge context, application context, skill resources, tool results and previous findings through short source aliases. Optional tool-free LLM grounding validation checks proposed findings against their selected sources; validation diagnostics are available in the Web UI. See [Evidence Source Validation](docs/knowledge/evidence-source-validation.md).
- Optional adaptive read-only planning before the main agent loop, including focused additional Knowledge research and configurable limits. Planning, evidence validation and sub-run capabilities can be configured per project.
- Workspace-local `.cli-agent/project.toml` overrides and private project system prompts; explicit model, MCP, skill and capability selection for managed entry points.

**Skills and isolated execution**

- Native [Agent Skills](docs/skills.md) support: explicit activation, read-only UTF-8 resources, global catalogs, project restrictions, contextual configuration/files and collections, step-local selection and explicit delegation to sub-runs.
- Optional [Docker sandbox](docs/security/sandbox.md) for administrator-authorized installed skill scripts and generated code, with pinned local image identities, configurable interpreters, resource limits, native Docker and Windows/WSL transport. Docker is not required for ordinary agent use.
- Declarative typed Skill Tool Bindings in user/project configuration: per-binding input schemas, validated argument translation, separate tool identities, execution modes (`generic_only`, `bindings_only`, `both`) and exact-name approval/allowlist handling.
- Session-scoped sandbox artifacts, explicit context/artifact inputs and evidence-linked execution provenance; native deterministic skill inventory and script steps for Flow Runner, including text outputs and explicit skill-resource preloading for model steps.

**SDK, API and user interface**

- Experimental [Python SDK](docs/interfaces/sdk.md) with `AgentBuilder`, persistent sessions, host-defined tools and policy, direct MCP calls without history mutation, structured progress/approval callbacks, context injection, artifact access and per-request tool/Knowledge budgets.
- Local Agent API and native [AG-UI 1.0](docs/interfaces/api/ag-ui.md) HTTP/SSE run transport, including persistent threads, frontend tool calls, interrupt/resume approvals and cancellation.
- Embedded browser UI using the API, session persistence/restore, tool-call status, model-context inspection, and configurable title, controls, language, icons, themes, CSS and trusted Jinja templates. English and German translation catalogs.

**Data, knowledge and MCP integration**

- Deterministic [Data MCP](docs/mcp/mcp-data.md) analysis of structured workspace datasets: `wrap_data`, artifact chaining, filtering, aggregation, joins, derived columns, resampling, descriptive statistics, time-series interval/integration operations and bounded previews. Full table results can remain in session artifacts rather than the model context.
- SQLite-based vector indexing/search for OKF knowledge, semantic retrieval combined with OKF navigation, focused reentry and coverage assessments; standalone RAG tooling and optional read-only querying of externally managed ChromaDB collections. See [Knowledge Retrieval](docs/knowledge/knowledge-vector.md).
- Explicit selection of admin-defined MCP servers through `--with-mcp` and Flow configuration, workspace-access requirements for trusted profiles, user-facing MCP messages and configurable MCP tool timeouts.
- Configurable PDF page limits, ranged PDF reads, and optional vision analysis of workspace images; configurable time zone for agent time context.

**Agent-to-Agent (A2A) integration**

- Experimental native [A2A server](docs/interfaces/a2a/a2a-server.md) (`cli-agent-a2a-server`, optional `a2a` extra): expose a configured agent as a specialist to compatible external clients. Generate a public Agent Card from local TOML metadata and reuse the existing workspace, Knowledge, Skills, model and exact-tool approval policies for each independent request.
- Experimental native [A2A client](docs/interfaces/a2a/a2a-client.md): select multiple peers in user or workspace configuration, discover their Agent Cards and expose them as `a2a__<name>__ask` tools in the main agent execution phase across CLI, API/Web UI, Flow Runner and SDK. The model receives bounded, untrusted capability descriptions and a generic coordination instruction to resolve dependencies between agents; no hard-coded orchestration sequence or external A2A SDK is required.

- A2A client interoperates with Task-returning peers: extracts completed text artifacts and polls pending Tasks using the same authorized endpoint under a single timeout, without resubmitting the request. Direct Message support is unchanged.

**Declarative workflows**

- Reusable Flow Roots (`--flow-root`) separate reviewed definitions, prompts and scripts from project data; typed root inputs/defaults, workspace-local TOML/JSON input files and CLI input overrides. Existing workspace-local flows remain supported.
- Conditional `when` execution, explicit JSON artifact inputs, JSON Schema contracts for model outputs and sub-run results, step-local tool policies and scoped OS writes, inherited system prompts and configurable bounded `foreach` capacity.
- Deterministic filesystem inventory and Markdown section planning, JSON grouping, joins, projections, exhaustive partition validation, fragmentation and concept/outline processing operations, without model calls for these steps.
- Trusted [Python-script steps](docs/flow/flow-python-script.md) with explicit JSON I/O and independently selected interpreters; trusted [semantic output validators](docs/flow/flow-output-validator.md) for model outputs and checkpoints.
- Compact completed subflow checkpoints and controlled resume, bounded run-start checkpoint discovery, and explicit `--delete-invalid-checkpoints` regeneration of schema-invalid checkpoints. See [Flow Runner](docs/flow/flow.md).

**Auditability and diagnostics**

- [AI output labeling](docs/security/output-labels.md) for explicit model-generated files: CLI and Flow controls plus an enforceable administrative minimum. Metadata includes configured model/provider, software version, UTC timestamp and SHA-256 of stored bytes; inline labels for human-readable MD/TXT and unchanged structured JSON output contracts.
- Optional administrator-controlled, metadata-only [security audit event stream](docs/security/security-audit.md) for selected MCP and A2A connection, approval, dispatch and rejection events, MCP contract drift and A2A request outcomes; no raw prompts, arguments or credentials. Protected log collection remains a deployment responsibility.
- Optional local [OpenTelemetry](docs/security/telemetry.md) tracing and SDK diagnostics for tool arguments and Knowledge retrieval, with explicit opt-in and separate trust boundaries.

### Changed

- The public PyPI distribution is `shuewe-cli-agent` to avoid the unrelated `cli-agent` package; the console scripts and Python SDK import package remain unchanged. Releases are published by protected, validated stable or pre-release version tags (alpha, beta and RC; only stable releases require main ancestry) using PyPI Trusted Publishing after the full CI and security gates.
- Reworked the agent's working context, evidence cleanup and source retention to support incremental reasoning, bounded provenance and reuse across a session. Repeated semantic validation rejections for the same evidence ID are compacted in the model projection; successful corrections hide superseded feedback without removing the underlying diagnostic transcript.
- Improved OKF navigation, focused recovery, Knowledge coverage reporting, phase-specific logging and Web UI visibility into active/failed model contexts.
- Data and sandbox artifacts are session-scoped, with bounded metadata/preview responses and explicit publication or export for external delivery. Data MCP uses OS read/write capability selection rather than a separate unrestricted filesystem capability.
- Refactored package internals into cohesive runtime, model, context, interface, settings, platform, security and workflow components. Use the documented CLI commands and public SDK instead of private import paths.
- Made English the canonical project and documentation language; retained German guides and historical security reports. Updated architecture, data-flow diagrams, deployment guidance and security control mapping.

### Fixed

- Improved Flow resume and checkpoint provenance for nested/late-bound `foreach`, prior-output state and conditional subflows; concrete output collision/preflight checks distinguish active from speculative paths.
- Improved JSON response repair, schema/semantic validation retries and handling of incomplete Knowledge assessments; corrected evidence source/compaction bookkeeping and retained referenced artifact metadata.
- Fixed Windows process startup and path handling, including long command lines, Jupyter stdio environments, drive-rooted/drive-relative paths, UTF-8 subprocess input, virtualenv interpreter selection and Python subprocess-tree cleanup on failures or timeouts.
- Improved browser startup, session restoration, working-context diagnostics and tool-call correlation across interrupted/resumed runs.
- Hardened skill binding validation (including defaults and enum values), delegated artifact scope, execution-mode enforcement and skill activation feedback after session reset.

### Security

- Enforced TLS 1.2 or newer for core HTTPX transports while retaining certificate/hostname verification, the existing CA store and permitted loopback HTTP. External processes and other transports retain separate trust boundaries.
- Outbound A2A connections require an explicit machine-wide `network.a2a_allowed_hosts` grant, same-origin Card/RPC endpoints, verified TLS 1.2+ for remote peers, and exact endpoint-bound optional client bearer credentials from environment variables. Remote servers require TLS and bearer authentication; insecure HTTP and anonymous server modes require explicit opt-in and literal loopback binding. Delegations use existing exact-tool approvals and emit metadata-only security audit events when auditing is enabled; remote agents independently enforce their own execution policies.
- Strengthened deterministic tool authorization and workspace isolation: exact tool selection, per-step write scopes, verified artifact inputs, path/link validation, and separate trusted Flow host-code and sandbox execution boundaries.
- Generated code is offline-only; network-enabled skills can execute only installed scripts with an explicit administrator network grant and exact-tool approval. Offline sandbox calls still require all capability checks; native skill tools have distinct approval identities.
- Telemetry requires both an explicit administrative grant and user/project opt-in. Security audit logging is independently controlled by machine policy and disabled by default.
- Updated vulnerable dependencies (`pypdf`, `certifi`, `PyJWT`, `urllib3`, `lxml-html-clean`, `filelock`) and introduced strict locked core, web and telemetry dependency-audit jobs on Windows/Linux.
- Added mandatory Bandit static analysis (zero unresolved findings), redacted Gitleaks history scanning, pinned direct GitHub Action revisions, and deterministic adversarial tests with hostile simulated model responses. Runtime invariants no longer rely on production `assert` statements that disappear under optimized Python; security tests also run with `python -O`.
- Expanded cross-platform coverage and compatibility tests (Python 3.11–3.14), package-install checks, consolidated same-run security evidence (JUnit, coverage, dependency inventories, scans, SBOM, checksums and manifest), and main-branch artifact provenance attestations as publishing gates.
- Added [security disclosure guidance](SECURITY.md), a [control evidence map](docs/security/security-controls.md) and an [enterprise deployment checklist](docs/security/company-deployment-checklist.md). Automated verification does not substitute for independent security assessment, real-model red teaming or deployment approval.

### Removed

- Removed the former proprietary Agent API run/status/events/approval endpoints under `/sessions/{id}/runs` in favor of AG-UI 1.0. Browser reconnection remains a separate local UI feature. Clients using the former run API must migrate to the documented `/ag-ui` transport.

### Upgrade notes and known limitations

- **Distribution migration:** If installed via pipx under the previous local distribution name `cli-agent`, uninstall that installation before installing `shuewe-cli-agent` to avoid conflicting entry points. User/project/admin configuration paths remain unchanged.
- **Telemetry:** Existing user/project telemetry opt-ins are no longer sufficient. Configure `[telemetry].enabled = true` in machine-wide `admin_config.toml` as well if tracing is approved.
- **Skills and sandbox:** Skills are disabled by default. Review installed skills and configure administrator-authorized runtimes explicitly; network access is never granted merely by activating a skill. Prefer exact skill/binding names in approval and Flow tool lists.
- **Reusable flows:** Ordinary JSON checkpoints are not automatically invalidated when source data, inputs or flow definitions change. Use distinct output paths or explicit overwrite/regeneration where appropriate. Trusted Flow Python scripts retain host permissions and are not sandboxed by default.
- **AI output labels:** The administrative minimum defaults to `inline`, including without an admin policy file; `sidecar` preserves output bytes, while `inline` adds a visible label to MD/TXT and also writes metadata. The label defaults to the end of the document; configure `ai_label_position = "start"` for reader-facing reports. Choose sidecars for machine-read documents if machine policy permits. The admin minimum cannot be reduced by a user or step. Labels identify the configured model, not an independently verified provider-side model identity; they are not signatures or comprehensive labeling of arbitrary tool-generated artifacts.
- **Experimental A2A profile:** Both client and server implement stateless, blocking A2A 1.0 JSON-RPC `SendMessage` with direct text responses, not full protocol conformance. No streaming, persistent Tasks, shared conversation context, binary transfers, remote interactive approval forwarding or automatic retries. Only the explicit outgoing message is sent; remote replies are untrusted data and remote side effects are not rolled back by timeouts. Review the [client](docs/interfaces/a2a/a2a-client.md) and [server](docs/interfaces/a2a/a2a-server.md) deployment limits before enabling them.
- **Optional ChromaDB:** The `rag` extra remains available but is outside the v1.1 core security baseline because its dependency tree has unresolved vulnerability findings. Its separate audit is advisory; a successful scan does not imply absence of vulnerabilities. Do not deploy it in restricted profiles without separate assessment. SQLite/OKF does not require the extra.
- **Trust and deployment:** Managed CLI/API/Flow entry points enforce machine policy; trusted SDK hosts, external MCP processes, installed scripts and deployment infrastructure require their own review. The audit stream is not tamper-proof, and core client network restrictions are not an OS-wide firewall.

See [CI and release policy](docs/architecture/ci-release.md) and [security documentation](docs/security/security.md) for scope, verification and deployment details. This section describes the release candidate; the release date and version heading will be finalized when v1.1.0 is cut.

## [1.0.0] - 2026-09-30

First stable release of cli-agent.

### Added

- Local command-line agent for configurable OpenAI-compatible and local LLM endpoints.
- MCP integration with explicit/session approvals, workspace-restricted OS and Data MCP tools, and administrative network, MCP, credential and auto-approval policy.
- Explicit file/web context, Confluence support, optional OKF retrieval and prompt templates.
- Declarative multi-step workflows with `foreach`, checkpoints, subflows, retries and multi-turn conversation steps.
- Optional localhost-only browser UI.
- Reproducible wheel/source distribution builds, CycloneDX SBOM and SHA-256 checksums.

[Unreleased]: https://github.com/sHuewe/cli-agent/compare/v1.0.0...main
[1.0.0]: https://github.com/sHuewe/cli-agent/releases/tag/v1.0.0
