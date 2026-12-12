# Security audit evidence and operational integration

## Scope and audit stream

Machine policy may enable the metadata-only security event stream:

```toml
[security_audit]
enabled = true
revision = "approved-policy-2026-01"
```

The default is disabled. User/project logging or telemetry settings do not
enable the stream. The administrative revision is a non-secret operator
label, not proof of the effective policy content. Prepared runtimes emit
bounded JSON lines to stderr with timestamp, random runtime correlation ID,
sequence number, policy revision, event/outcome and an optional SHA-256 of
a registered server/tool identifier. Unknown model-generated names are
omitted. Hashes of registered identifiers provide correlation, not secrecy.
The stream is independent of ordinary diagnostic logging and OpenTelemetry.

Events cover MCP connection outcomes, contract drift, admin/session/callback
approval decisions, dispatch and result status, and selected rejected tool
requests. Callback approval includes explicit process preapproval as well as
interactive approval; the stream does not distinguish them. No raw arguments,
prompts, model results, paths, URLs, credentials or exception strings are
emitted. Tool errors are not proof of a network or filesystem policy rejection.
Not all internal, subprocess, external MCP, direct web and SDK-host actions
are covered. In particular, this is not a comprehensive administrative
access log. Trusted SDK hosts constructing an Agent directly remain separate.

The stream is **not tamper-resistant**. A local user can redirect or suppress
stderr, stop the process, or use other applications. A deployment owner must
collect the stream through a trusted host/collector, restrict access, define
retention, monitor ingestion failures and review privileged events. A write
failure is counted and reported on a subsequent successful record, if any;
no delivery or complete accounting guarantee is made. Do not enable until
the recipient, handling of ordinary stderr and data classification are reviewed.
Do not place the revision label or source in the public deployment repo.

## Deterministic adversarial regression suite

The dedicated Windows/Linux CI job runs existing and new boundary tests:
synthetic compromised-model requests, denied approvals, schema/allowlist
rejections, unknown tools, host and TLS policy, workspace traversal, MCP
identity collisions, external Flow Root/input constraints and sandbox grants.
The full agent-loop scenarios inject synthetic malicious file/web context,
OKF retrieval content, MCP instructions and MCP results, then deliberately
simulate a model following the instruction. They assert that the unauthorized
external tool remains blocked and the synthetic data stay out of the audit
stream. Retrieval and model/transport responses are stubbed; no real LLM,
production endpoint, confidential document or credential is needed.
Both standard and optimized Python (`-O`, `PYTHONOPTIMIZE=1`) security
regression runs retain JUnit XML as required audit evidence. Optimized
execution applies to the agent test process; intentionally isolated workers
may have independent interpreter environments. Actual model-driven
red teaming and independent penetration tests require separate execution and
sign-off. No semantic immunity to injection or misuse of granted capabilities
is implied.

## Supply chain and consolidated evidence

All direct GitHub Action references in these workflows are pinned to commit
SHAs. Review updates to these pins and transitive action dependencies.
Bandit scans Python source using an isolated version-pinned tool. Every
unresolved finding and incomplete scan fails the required CI gate. Source snippets
are omitted from the retained report. Gitleaks uses the pinned open-source
CLI and scans reachable Git history with redaction, failing on findings or
execution errors. It cannot prove the absence of secrets. Investigate false
positives individually; never add a blanket waiver.

The main Tests workflow assembles a same-run evidence bundle, including
cross-platform coverage, dependency inventory and findings, JUnit XML,
Bandit results, package/SBOM/checksums and a JSON hash manifest identifying
the exact CI revision and job conclusions. PR CI may test GitHub's merge
commit rather than the branch head. Missing required files or failed jobs
mark the report incomplete and fail its job; the evidence is still uploaded
where available. Optional Chroma RAG and separate Docker integration retain
their own workflow evidence and must be assessed separately.

On main, after required checks, GitHub artifact attestations record signed
build provenance for the package, SBOM and checksums; only that job receives
OIDC/attestation write permissions. Verify the attestation against the
repository and approved workflow before deployment (for example
`gh attestation verify <wheel> --repo sHuewe/cli-agent`). A signature
establishes provenance, not absence of vulnerabilities. Preserve evidence
with the approved release instead of relying on the 30-day CI retention.
Publishing requires the successful evidence and provenance jobs in addition
to its existing gates. Advisory findings and deployment risk acceptance still
require human review; no automated compliance claim is made.

## Static analysis baseline (Bandit 1.8.6)

The initial scan reported 89 findings (87 low, two medium). All 78 B101
assert statements in production source were replaced by explicit runtime
invariants, preserving AssertionError semantics under optimized Python.
Two B105 JSON selector false positives were removed by naming the variables
for their actual purpose; B406 was removed by using HTML text escaping
without XML parsing, and B110 now emits a fixed metadata-only warning.

Only seven site-specific exceptions are intended, each justified at its source:

| Rule | Location | Reason |
| --- | --- | --- |
| B404, B603 | context/pdf_text.py | Fixed Python module, PDF bytes on stdin, validated numeric limits, safe-path reduced environment, timeout; no shell. |
| B404, B603 | security/mcp_schema_guard.py | Fixed worker module, reduced safe-path environment, JSON via stdin, bounded worker requests/timeouts; no shell. |
| B404 | workflows/flow_python_script.py | Process-group constants for explicitly trusted Flow code. Static script/interpreter identity checked; no shell; child retains host permissions. Windows taskkill uses an absolute system path or direct-child fallback. |
| B108 (two sites) | sandbox/runtime.py | Container-local private tmpfs, no host /tmp, enforced restrictive mounts and unprivileged user. |

No global Bandit rule exclusions. Local nosec exceptions do not constitute a
security proof; re-evaluate them when the affected code or trust model changes.
The report preserves the scan output and fails on unresolved findings; CI
also verifies optimized execution. The initial result was a scanner finding
count, not 89 confirmed vulnerabilities.
