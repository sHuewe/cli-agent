# Security audit evidence and operational integration

## Scope and audit stream

Machine policy may enable the metadata-only security event stream:

```toml
[security_audit]
enabled = true
revision = "approved-policy-2026-01"
```

The distributed admin example and Windows setup script enable the local
stream by default, without configuring remote export. If no admin policy
or security_audit section exists, the runtime default remains disabled.
User/project logging or telemetry settings do not enable the stream. The administrative revision is a non-secret operator
label, not proof of the effective policy content. Prepared CLI/Flow runtimes,
standalone API sessions and embedded Web UI sessions apply the same
administrative audit policy before connecting to MCP services. Each enabled
agent emits a `policy_active` record at initialization. Prepared runtimes emit
bounded JSON lines to stderr with timestamp, random runtime correlation ID,
sequence number, policy revision, event/outcome and an optional SHA-256 of
a registered server/tool identifier. Unknown model-generated names are
omitted. Hashes of registered identifiers provide correlation, not secrecy.
The stream is independent of ordinary diagnostic logging and OpenTelemetry tracing.
An optional administrator-only OTLP/HTTP JSON sink exports the same records.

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
no delivery or complete accounting guarantee is made. Review the recipient,
handling of ordinary stderr and data classification before deployment.
Do not place the revision label or source in the public deployment repo.

## Optional remote security audit sink

To additionally export the same JSON audit records to an OTLP/HTTP receiver,
set the following in the protected machine-wide admin configuration:

```toml
[security_audit]
enabled = true
revision = "policy-2026-01"

[security_audit.remote]
enabled = true
protocol = "otlp-http"
endpoint = "https://collector.example.org:4318/v1/logs"
timeout_seconds = 3
# ca_file = "/etc/cli-agent/collector-ca.pem"
# token_env = "SECURITY_LOG_TOKEN"
```

The endpoint is a complete HTTPS URL. The transport uses the standardized
OTLP/HTTP JSON ExportLogsServiceRequest format (not arbitrary REST JSON);
the original compact audit JSON is the log body and its timestamp is mapped
to OTLP timeUnixNano. The static service name is cli-agent and the scope is
cli-agent.security-audit. The receiving collector must accept OTLP/HTTP JSON.
No tracing extra is needed; the existing HTTPX dependency is used. Tracing
configuration and OTEL_* variables do not affect this sink.

TLS verification is mandatory (TLS 1.2 minimum, default certifi trust roots).
An optional administrator-selected absolute CA file adds enterprise trust
roots; protect that file too. Redirects, proxy environment settings and
environment-derived CA settings are not honored. Optional token_env names
a process environment variable containing a raw bearer token, not a header
or a secret stored in TOML. Missing or invalid configured credentials and
unreadable CA files fail initialization. Keep credentials under deployment
control; the token is not emitted in audit events.

The exporter is disabled by default and independent of user/project logging
and tracing. Remote activation requires the security audit to be enabled.
It preserves local stderr output even on remote failures. A bounded
256-record in-memory queue is shared per effective remote configuration;
a daemon worker exports batches of up to 32. Queue insertion does not wait
for network I/O. Failed/partially rejected batches are counted, not retried;
overflow drops new remote records. Warnings are metadata-only; queue drops are reported by the worker and
remaining drops at orderly process exit. Transport timeouts apply to
HTTP operations, not a guaranteed wall-clock deadline. Normal process exit
attempts a bounded three-second flush; abrupt termination or a slow receiver
can lose records. No persistent queue or exactly-once delivery is provided.
Restart processes after policy changes. Monitor collector ingestion and
sequence gaps; the remote stream is not a tamper-resistant host audit log.

### Collector integration example

An administrator can run an OpenTelemetry Collector configured with an
OTLP HTTPS receiver and a log pipeline. For a test deployment only, a
minimal collector configuration (certificate and key must be provisioned,
and the ingestion port restricted to approved clients):

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
        tls:
          cert_file: /etc/otel/tls/collector.crt
          key_file: /etc/otel/tls/collector.key
exporters:
  debug:
    verbosity: basic
service:
  pipelines:
    logs:
      receivers: [otlp]
      exporters: [debug]
```

Replace the debug exporter in production with the enterprise-approved sink,
configure authentication, access controls, retention and monitoring, and
validate ingestion of security audit events. The collector can transform
or forward these events to the enterprise logging system without changing
cli-agent. The original stderr stream also remains an integration option.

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
the exact CI revision and job conclusions. The original immutable distribution
artifact is compared to the installed-wheel contract records from both
platforms and the immutable release package, including source revision,
lockfile SHA-256, distribution names and hashes, and test evidence hashes.
Both platform contract jobs must succeed; the report fails closed for
missing or mismatched identities or evidence. Only the approved package
artifact ID and checksum-manifest hash are supplied to attestation and PyPI
publication. Both jobs independently recheck the downloaded package bytes
against that approved manifest. PR CI may test GitHub's merge
commit rather than the branch head. Missing required files or failed jobs
mark the report incomplete and fail its job; the evidence is still uploaded
where available. Optional ChromaDB/LanceDB and separate Docker integration retain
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

The experimental A2A server uses the same prepared-agent policy and audit events for every independent request. Its gateway additionally emits metadata-only `a2a_request` events (`started`, `success`, `failed`) for authenticated delegations. These are execution outcomes, not a guarantee of transactional rollback or authorization of individual users.
