# Enterprise rollout checklist

This checklist applies to `cli-agent` deployments using only internal LLMs. It is an operational approval checklist, **not a replacement for an independent security review**.

Docker Compose and the Python Validator are not part of the core package. If separately maintained servers from `cli-agent-mcp` are installed or connected, each requires its own security assessment and approval.

## Status of technical mitigations addressed during review

The following items document the current hardening status. A checked item indicates that its technical protection is implemented in the core agent and covered by tests/CI. Organizational and operational decisions below remain open for the specific enterprise rollout.

- [x] **Network access limited to explicit destinations.** Model, HTTP MCP and web hosts use separate exact host allowlists. Remote destinations require HTTPS, and URL credentials are rejected. Each web redirect is independently validated; HTTP clients do not implicitly inherit proxies/environment configuration (`trust_env=False`). User configuration cannot override routing/proxy headers such as `Host` or `X-Forwarded-*`.
- [x] **Security policy separated from user configuration.** Network allowlists, external stdio launch profiles, instruction trust and permanent tool auto-approvals belong exclusively in machine-wide `admin_config.toml`. User `config.toml` cannot relax these boundaries.
- [x] **Restrictive defaults without admin policy.** With no `admin_config.toml`, model and HTTP MCP access are localhost-only, web access is disabled, external stdio MCPs are prohibited and no external tool auto-approvals or trusted instructions are granted.
- [x] **Windows admin policy protected against ordinary user changes.** `scripts/setup-admin-config.ps1` requires elevation, protects file and parent directory with ACLs based on well-known SIDs, validates `icacls` results and writes BOM-free UTF-8. Existing policy is replaced only after confirmation or explicit `-Force`.
- [x] **External stdio MCPs individually bound to administrative profiles.** The former global `allow_untrusted_stdio` setting was removed. Each external stdio MCP requires its own `[[mcp.trusted_servers]]` launch profile. User configuration refers to it only by name; command, args and environment come from admin policy. Trusted stdio commands must use absolute executables or `{python}`, not PATH-based executable identities. Runtime placeholders such as `{workspace_directory}` are resolved by the agent.
- [x] **Tool execution guarded by approvals.** External MCP tools require interactive approval by default. Permanent admin auto-approvals are bound to `[[mcp.trusted_servers]]` and a pinned tool contract. HTTP MCP identities require matching name, transport, full normalized endpoint and configured headers; stdio launch identities come entirely from admin profiles. Session approvals remain in-memory and bound to exact tools.
- [x] **MCP instruction trust explicitly limited while retaining functionality.** Built-in MCPs are part of the managed application. External MCP instructions are untrusted by default and supplied as reference data in a transient synthetic `user` message immediately before the real user request. Only an identity-bound administrative `trust_instructions = true` approval places them in the system prompt. The synthetic message is never persisted in conversation history.
- [x] **Built-in OS writes separately protected.** `--with-os-write` enables the capability, but mutating tools still require approval. Trusted-server auto-approvals cannot bypass the built-in rule; explicit session approval is limited to the specific tool.
- [x] **Workspace file access hardened.** Absolute paths, `..`, Windows drives and symlink escapes are rejected. Known secret/credential, `.git`, `.cli-agent` and log paths cannot be read or used as mutation targets. Read sizes are bounded.
- [x] **Absolute workspace paths no longer disclosed to the model.** The system prompt describes relative workspace paths; absolute resolution stays internal to MCP startup.
- [x] **Web, knowledge and explicit file context treated as untrusted input.** Reference data are provided in the same transient synthetic user message. Actual user input is preserved in working context and the synthetic message does not enter `self.history`.
- [x] **Generous emergency safety limits on MCP sizes.** Tool counts, instructions, descriptions, schemas, total metadata and individual results have fixed ceilings well above normal usage, acting as last-resort protection against broken or compromised servers.
- [x] **OKF/Knowledge access contained inside the chosen root.** `mcp_servers.config.repository` (named OKF source) specifies a separate read-only filesystem boundary, potentially outside the project workspace. Relative escapes, absolute follow-up paths, symlink/reparse escapes and hardlink aliases are rejected; read/index limits apply. The MCP enforces repository containment and document validation; the Knowledge phase limits tool calls and validates the final source-reference selection. **Selecting the OKF root remains user configuration and is not constrained by an administrative allowlist.**
- [x] **Logging and debugging data-minimal by default.** Prompt, tool argument, model message, tool result recording in the debug trace is opt-in. Approval previews bound large contents but deliberately do not redact arguments solely because of sensitive-looking field names; see [security.md](security.md#approval-preview-and-argument-redaction). User-configured log paths must remain relative under the cli-agent state directory; absolute paths and traversal are rejected.
- [x] **Optional Docker/code-execution MCPs removed from core.** Docker Compose and Python Validator were moved to `cli-agent-mcp`; Docker daemon and container execution privileges are no longer part of the default core attack surface.
- [x] **Dependencies and tests tightened.** `cryptography` is explicitly declared only in the dev extra for TLS tests; `certifi` is a direct runtime dependency and `coverage` a direct dev dependency. CI verifies `uv.lock` with `uv lock --check` and runs `uv sync --frozen --extra dev` against precisely the locked environment. Security regression tests cover admin policy, networking, MCP approvals, size limits, lifecycle, workspace paths, OKF and tool dispatch. GitHub Actions tests Windows and Ubuntu with Python 3.11.

## Approval prerequisites for a concrete rollout

Use the [data-flow inventory](../architecture/data-flow.md) and [security control map](security-controls.md)
to record the approved runtime profile and evidence for each control.
A checked upstream mitigation is not a statement of organizational compliance.

Source code alone cannot satisfy the following requirements. They must be reviewed and documented for the specific company installation.

- [ ] The model endpoint is operated internally and its exact host is present in machine-wide `model_allowed_hosts`.
- [ ] HTTP MCP and web context are enabled only for necessary, reviewed internal hosts.
- [ ] Only known, audited MCP servers are active.
- [ ] Every external stdio MCP has its own reviewed administrative `[[mcp.trusted_servers]]` launch profile before use. Command, args, environment and runtime placeholders have been explicitly approved.
- [ ] Permanent MCP auto-approvals are limited to necessary external tools and pinned to the reviewed server identity/tool contract. Changes to URL, command, args, headers, explicit environment values, tool descriptions or schemas require reapproval or fall back automatically to interactive approval.
- [ ] `trust_instructions = true` applies only to MCP servers whose operational instructions are intentionally trusted. Leave it off for normal HTTP MCPs; their instructions still enter as untrusted reference data.
- [ ] If OKF is used, note that `mcp_servers.config.repository` (named OKF source) is a user-selected local knowledge source, whose relevant content may be forwarded to the configured LLM. Selecting the root is intentionally not an administrative authorization boundary; the tools remain read-only and contained to that root.
- [ ] If the browser UI uses project templates or stylesheets, review and protect the effective UI configuration and assets as part of the trusted approval surface. Do not approve tools through unreviewed project layouts; use terminal approvals or the packaged layout without unreviewed customization. See [custom UI trust boundary](security.md#optional-local-web-ui).
- [ ] Review what confidential data may be stored in each workspace. Technical secret filters provide defense in depth, not a replacement for data classification.

## Host and network hardening

- [ ] The user account and its local permissions meet enterprise policy. Local administrator rights are treated as an explicit trust boundary; machine-wide policy changes require elevation.
- [ ] Outbound firewall policy permits only the internal LLM endpoint and explicitly approved internal MCP/web hosts, as required by the organization.
- [ ] Installation directories and local logs are secured to enterprise standards.
- [ ] OS, Python dependencies and installable artifact are versioned and maintained.
- [ ] Optional packages with extra host permissions or code execution are absent unless required by the approved use case.

## Data and logging

- [ ] Verify negotiated TLS versions and certificate validation for the exact deployed transports. Core HTTPX clients enforce TLS 1.2+ and retain the existing CA bundle; optional OTLP/gRPC, external services and subprocesses require separate review. Loopback HTTP remains an explicit exception.
- [ ] Keep administrative `[telemetry].enabled = false` (default) unless local tracing is explicitly approved. Omit the optional extra when unused. Review collector forwarding and OS-level egress if granted; restart existing processes after revocation.
- [ ] Explicit session snapshots, evidence sources, temporary artifacts, logs, debug traces and Flow checkpoints are subject to project separation, retention and deletion rules.
- [ ] Review SDK embedding, trusted Flow Python subprocesses, installed Skills and sandbox networking independently if enabled.
- [ ] If the Flow Runner is used, review the selected Flow Root and all trusted definitions, prompts, scripts, validators, interpreter/configuration selections and imported dependencies. Protect shared definition directories against unauthorized modification; use a fixed reviewed revision. An external Flow Root does not grant agent OS access to that directory, and trusted host Python is not sandboxed.
- [ ] Review root inputs for sensitive content and scope; keep credentials out of input files and CLI arguments. Use separate output paths or content-addressed checkpoint keys where needed to prevent stale ordinary checkpoints after parameter or source changes. Keep concurrent writers out of the same workspace.

- [ ] Administrative `[logging].allow_debug_trace = false` (default) denies content-bearing debug traces. Grant only during explicitly approved diagnostics; restart existing processes after revocation and securely delete trace files according to retention rules.
- [ ] The internal LLM endpoint's retention and access rights are reviewed; there is no unintended external telemetry or training redistribution.
- [ ] Before support bundles or backups, inspect/remove `.env`, `.cli-agent`, logs, credentials and keys.
- [ ] Define what data may enter prompts and which data classifications are excluded.

## Review and sign-off

- [x] The automated pytest suite runs in GitHub Actions on Windows and Ubuntu using Python 3.11 and dependencies pinned by `uv.lock`.
- [ ] Verify the approved core deployment does not install `rag` or `lance` or their backend dependency trees, and does not configure ChromaDB or LanceDB Knowledge sources. Each optional integration requires separate security assessment and explicit approval; OKF works without either.
- [ ] Review the final revision's [dependency audit reports](../architecture/ci-release.md#dependency-vulnerability-assessment), resolve findings affecting the approved profile, record excluded optional integrations and assess deployment-specific dependencies outside the reference profiles. Locking improves reproducibility but does not replace vulnerability assessment.
- [ ] Ruff and `compileall` checks pass for the final approved revision where required.
- [x] Hardening and regression tests consider prompt injection/untrusted context, MCP exfiltration, external stdio servers, path/symlink access, invalid tool calls, oversized MCP results and lifecycle failures.
- [ ] Independent security review is completed or formally accepted for production rollout.
- [ ] Responsible owner, purpose, allowed endpoints, active servers and approval expiration are recorded.
- [ ] Rollback is tested: stop the agent, disable MCP servers, restore admin/user configuration and rotate tokens as necessary.

## Optional MCP extensions

Extra MCP packages are not automatically covered by general `cli-agent` approval. Docker daemon access, container execution and other host-level capabilities require separate assessment only when the relevant external MCP package is actually installed and activated. External stdio extensions additionally require their own administrative launch profile.

## Minimum approval decision

Core technical findings have been addressed or documented with mitigations in [security.md](security.md). An internal pilot or organization-wide rollout additionally requires completing the remaining operational/organizational checks and obtaining documented approval from the responsible security owner.

- [ ] Review the [security audit integration](security-audit.md): if enabled, assign a non-secret policy revision, collect the stderr stream in an approved protected sink, restrict access and review delivery, retention and event coverage. Do not claim tamper resistance from the runtime alone.
- [ ] Preserve the consolidated evidence package, separate Docker/optional RAG evidence if applicable, triaged static findings and verified main-branch artifact provenance for the approved release. Record actual model red-team and independent assessment results separately.

- [ ] Review the [AI output labeling policy](output-labels.md) for explicit model exports. Set `[output].minimum_ai_label` where required; confirm disclosure of model/provider identifiers, check the hash-linked sidecars and apply a separate labeling policy to deterministic publication steps, existing checkpoints and externally produced artifacts.
