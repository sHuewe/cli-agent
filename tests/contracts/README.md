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
| `test_external_mcp.py` | Admin-registered stdio processes, required workspace capability, denied/approved and invalid tool calls, live schema and contract pinning, user cannot register arbitrary executable |
| `test_network_and_audit.py` | Admin network restrictions, model redirects, credential binding before remote transport, blocked MCP host, debug trace dual opt-in, metadata-only security audit and SDK events, ungranted code execution |
| `test_a2a_security.py` | Admin host allowlist, discovery without credentials, exact credential binding, actual approved/denied delegation, cross-origin card rejection |
| `test_agent_phases.py` | Session history/reset, phase events and token usage, planning on/off and no planning writes, evidence/validation on/off and evidence persistence, sub-run switch, image input on/off, JSON response and Ollama/data tool integration, skill activation and bounded resources |
| `test_knowledge_and_delegation.py` | Real OKF retrieval, untrusted navigation reference rejection, knowledge reentry and shared limit, disallowed implicit retrieval, sub-run permission inheritance/no recursive delegation |
| `test_entrypoints.py` | Real CLI output and minimum admin AI label, workspace project config vs machine policy, Flow tool/path policy and checkpoint resume, authenticated AG-UI approval interruption/resumption and invalid/replayed requests |

## When migrating the engine

Keep the tests and their assertions as the acceptance baseline for the new
engine. The admin policy, SDK/CLI/Flow/API contracts, tool schemas, phase
switches and security effects should remain the same. A failed contract is
a regression candidate, not an instruction to loosen the expected policy.

The model scripts deliberately use the existing model-facing tool names and
structured phase responses (e.g. plan JSON, evidence validation and OKF
selection tokens). These wire fixtures are separate from implementation
classes. If the new engine changes internal model turn counts or structured
output serialization without changing the user-visible contract, adapt the
**wire fixture** to express the same scenario, and document why. Do not remove
negative scenarios or relax expected side effects, resource boundaries,
approval decisions or public events just to make a migration pass.

This baseline reflects the release branch when it was created. Inline
images are supported but a separate image-extraction phase is not yet part
of that baseline; no test requires raw images to persist in follow-up
history. Add extraction-specific tests alongside that functionality before
the migration. Optional real Chroma/RAG, real container sandbox isolation,
remote TLS infrastructure and browser rendering continue to require their
existing dedicated tests and integration environments. Neither line coverage
nor a passing contract suite alone proves security equivalence. Evaluate
LLM answer quality separately on representative tasks.
