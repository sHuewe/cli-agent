# Engine-independent runtime contracts

These tests define a deterministic compatibility baseline for replacing the
agent engine. They supplement (not replace) the existing unit, integration,
security and platform-specific tests. They are intentionally **not** answer
quality evaluations.

## Run

From the repository root, using the same dependency profile as CI:

```sh
uv sync --frozen --extra dev --extra telemetry
uv run --frozen --extra dev --extra telemetry python -m pytest tests/contracts -q
uv run --frozen --extra dev --extra telemetry python -O -m pytest tests/contracts -q
```

All contracts are included in the existing full-test and coverage jobs and in
the normal/optimized adversarial-security job on Linux and Windows. No real
model, API account, Docker daemon or external network access is required.
The real Chroma case skips if the optional dependency is absent; the dedicated
Linux/Windows optional Chroma CI job installs and verifies the locked RAG
profile, running the Chroma contracts with normal and optimized Python. The
real Docker integration remains in its dedicated workflow.

## Boundaries and test design

- Configure the real agent via TOML, including the independent machine-wide
  admin policy. The SDK explicitly selects that test policy. For CLI, Flow
  and API, the fixture redirects only the default admin policy **file
  location**, not its parser, defaults or enforcement.
- Drive the real runtime through the supported SDK, CLI command handlers,
  Flow Runner and AG-UI HTTP interface. No direct calls to the current
  engine, private runtime state or mocked execution/permission checks.
- Model endpoints are real loopback HTTP servers implementing deterministic
  OpenAI-compatible and native Ollama responses. An external stdio MCP peer
  runs in a real subprocess. An A2A peer implements the wire protocol on
  another loopback socket. AG-UI is exercised over the actual ASGI app.
- Predetermined model responses can attempt calls to tools the runtime did
  not offer, supply invalid arguments, invent navigation references or
  request mutations outside a grant. Assert both tool exposure and execution
  effects; absence from the advertised tool catalog alone is insufficient.
- Assert observable decisions, events and data boundaries: file contents,
  remote request journals, approvals, tool results, checkpoint behavior,
  history, structured SDK results, usage, audit records, and data delivered
  to models. Use unique synthetic secrets and side effects. Include positive
  controls so disabling every tool cannot make the tests pass.
- A strict request script fails for unexpected or unconsumed interactions.
  Assertions in test modules are rewritten by pytest even with Python
  optimization; helpers outside test modules must not rely on bare asserts
  for essential checks.

## Coverage map

| Contract file | Behavior covered |
| --- | --- |
| `test_workspace_security.py` | None/read/write workspace capabilities, allowlists and toggles, malformed and unadvertised calls, approval defaults/denials/errors/session isolation, traversal/absolute/excluded/protected/symlink paths, request tool budgets, direct SDK tool calls |
| `test_external_mcp.py` | Admin-registered stdio processes, required workspace capability, denied/approved and invalid tool calls, live schema and contract pinning, user cannot register arbitrary executable, wire diagnostic suppression, same-session SSE recovery and cancellation, no effect replay on redirects |
| `test_network_and_audit.py` | Admin network restrictions, model redirects, credential binding before remote transport, blocked MCP host, debug trace dual opt-in, metadata-only security audit and SDK events, ungranted code execution |
| `test_a2a_security.py` | Admin host allowlist, discovery without credentials, exact credential binding, actual approved/denied delegation, cross-origin card rejection |
| `test_agent_phases.py` | Session history/reset, phase events and token usage, planning on/off and no planning writes, evidence/validation on/off and evidence persistence, sub-run switch, image input on/off, JSON response and Ollama/data tool integration, skill activation and bounded resources |
| `test_knowledge_and_delegation.py` | Real OKF retrieval, untrusted navigation reference rejection, knowledge reentry and shared limit, disallowed implicit retrieval, sub-run permission inheritance/no recursive delegation |
| `test_entrypoints.py` | Real CLI output and minimum admin AI label, workspace project config vs machine policy, Flow tool/path policy and checkpoint resume, authenticated AG-UI approval interruption/resumption, correlated safe tool-status results and invalid/replayed requests |
| `test_progress_and_vision.py` | SDK approval/status event correlation and redaction, real approved/denied workspace image analysis, selective attachment re-extraction and reset revocation |
| `test_optional_chroma.py` | Real persistent Chroma with loopback embeddings, verified selection/provenance, no index creation on missing database, required/best-effort configuration |

## When migrating the engine

Keep the tests and their assertions as the acceptance baseline for the new
engine. The admin policy, SDK/CLI/Flow/API contracts, phase
switches and security effects should remain the same. Native tool names and
necessary native argument schemas are the intentional migration exception;
no legacy-name aliases or unchecked approval transfers. A failed contract is
a regression candidate, not an instruction to loosen the expected policy.

The model scripts deliberately use the existing model-facing tool names and
structured phase responses (e.g. plan JSON, evidence validation and OKF
selection tokens). These wire fixtures are separate from implementation
classes. If the new engine changes internal model turn counts or structured
output serialization without changing the user-visible contract, adapt the
**wire fixture** to express the same scenario, and document why. Do not remove
negative scenarios or relax expected side effects, resource boundaries,
approval decisions or public events just to make a migration pass.

This baseline now includes the separate, tool-free image-extraction phase.
The Vision model inherits the main model unless explicitly overridden;
planning, main and ordinary follow-up requests receive extracted text, not
raw attachments. The baseline also verifies targeted re-extraction and reset
revocation, actual Chroma retrieval and real container isolation through the
dedicated CI profiles. Remote TLS infrastructure and browser rendering
continue to require their existing dedicated tests and environments. Neither line coverage
nor a passing contract suite alone proves security equivalence. Evaluate
LLM answer quality separately on representative tasks.

See the [v1.2.0 migration acceptance baseline](../../docs/architecture/v1.2.0-migration-baseline.md) for the interface/security inventory, old tool identities and verification record.

## Astra trust-boundary upgrade gate (v1.2.0)

The additional contracts deliberately exercise actual native graph iterations,
real local provider/MCP traffic and effect journals. The built-wheel matrix
installs the candidate wheel with locked dependencies (no editable source
package) on Linux and Windows, runs the contracts plus the native provider,
workspace and reusable component suites, and archives the installed dependency
inventory, candidate wheel/lockfile hashes and JUnit results. This is a gate
for each candidate build, not a proof about a subsequently rebuilt release
artifact or the hash of each individual upstream wheel.

| Astra review area | Executable evidence |
|---|---|
| TC-02–05 / F-05–06 | Native deferred batch ID/name/argument tests, audit rejections and evidence cancellation; real stdio effect followed by model 503/retry; authenticated frontend result ID checks and consumed-result replay with old/new run ID |
| TC-07 | Two real SDK sessions with separate skill, evidence and artifact state; child paused at a real model response; same-owner queue waits, cancellation restores coordinator state, no child evidence promotion |
| TC-08–11 / F-04 | All five Harness filesystem operations reach a deliberately denying injected backend, without host-cwd fallback; independent hardlink and Windows junction contracts; exact mkdir grants; standalone native foreign/stale decision and existing denial/override tests |
| TC-12–14 / F-01 | Existing built-in OS-MCP Vision credential/TLS regressions; fresh process before project imports with socket audit events and loopback wire requests, both provider variants, retry, redirect, response cap without Content-Length, attachment extraction and workspace Vision |
| TC-15–18 / F-02–03 | Real HTTP MCP catalog pagination rejection and correlated RPC cancellation with a concurrent successful call; existing stdio revocation/metadata-only controls from #394 |
| TC-19–20 | Native skill snapshot cannot fall back to a host skill with the same name; read-only snapshot and offline interpreter tests; existing dedicated Linux Docker integration workflow |
| TC-21, TC-23–25 | Actual authorized local OTLP collector sees spans without prompt/argument/answer markers; existing security audit and debug trace redaction; real CLI JSON sidecar hash and real API session save/restore does not restore session approval or replay effects |

**Limits:** CPython socket audit events (selector loop for portably observable
connects) and loopback receivers detect regressions, not arbitrary native-library
or subprocess egress; the fresh process's workspace Vision check invokes the
production Vision implementation in-process, while built-in OS-MCP subprocess
coverage remains in the existing tests. The HTTP cancellation peer records a
notification, not a rollback of the remote effect. The standalone host still
owns once-only checkpoint consumption. The previous PR's route-replacement
test simulates publishing a new session route, rather than proving arbitrary
cross-task transport teardown. The Windows junction test is Windows-only;
the separate hardlink test is required on both CI platforms.
Real Docker/WSL and remote-executor deployment evidence, hostile concurrent
filesystem mutation, transport preparse resource bounds, source-code inspection
of the exact upstream wheels and operator-specific retention/egress controls
remain separate review/deployment tasks. A passing contract is not a security
certification.
