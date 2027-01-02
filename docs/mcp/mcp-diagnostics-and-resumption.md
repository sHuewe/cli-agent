# Managed MCP diagnostics and SSE resumption (v1.2.0)

This follow-up addresses U-02 (dependency diagnostic disclosure) and U-03
(same-session response resumption) from the pinned upstream trust-contract
review. It does not replace Pydantic AI's MCPToolset or the MCP SDK protocol
implementation. It also does not change the admin policy, tool contracts or
approval requirements.

## U-02 — Content-free managed diagnostics

The locked MCP SDK (1.30.0) logs raw wire messages at DEBUG level and can
include malformed JSON-RPC content in validation exception tracebacks at ERROR
level. Some calls in `mcp.shared.session` use the root logger directly;
`mcp.client.session` also uses the generic logger name `client`. FastMCP
3.4.16 can install its own stderr handlers and loads a cwd `.env` by default.
HTTPX/httpcore can log request URLs and response headers.

The managed lifecycle in
[`agent_mcp.py`](../../src/cli_agent/runtime/agent_mcp.py) installs
[`mcp_diagnostics.py`](../../src/cli_agent/security/mcp_diagnostics.py) filters
before connecting a subprocess or an HTTP peer:

- Raw dependency records from audited emitting loggers are discarded, not
  string-formatted, truncated or regex-redacted. This includes arguments,
  exception and stack payloads, and arbitrary extra record fields. Placing
  filters at the emitters also protects handlers attached directly to them,
  unlike filtering only a namespace parent.
- Direct root and generic `client` logger calls are filtered by dependency
  source path, not by message content. Unrelated host logging and its
  configured handlers/levels remain intact.
- All managed child stderr goes to the OS null device, not the terminal, a
  host logger or a temporary file. This is cross-platform and does not rely
  on a notebook's stderr providing a file descriptor.
- [Native startup](../../src/cli_agent/native/__init__.py) configures FastMCP
  before first import: `FASTMCP_ENV_FILE` points at the OS null device;
  `FASTMCP_LOG_ENABLED=false`. A workspace `.env` cannot configure FastMCP
  startup through its implicit dotenv loader.
- Existing product-generated lifecycle, tool status, result lengths, error
  categories, telemetry and security audit events remain. Cancellation
  notification failures report only request ID and exception type, without
  a raw traceback. The existing dual-opt-in local debug trace is unchanged;
  it does not restore dependency records or subprocess stderr.

**Scope and remaining assumptions:** These filters are intentionally
process-scoped in a managed cli-agent SDK/runtime process. They also affect
other uses of the same named MCP/FastMCP and HTTPX/httpcore loggers in that
process; they do not remove or reconfigure root/host handlers. An SDK host
that already imported FastMCP before cli-agent is trusted for that prior
initialization (including any dotenv settings it loaded). Explicit process
environment configuration and host code are deployment trust assumptions.
They may not be supplied by an untrusted workspace. Standalone native
components do not install the managed logging filters by themselves.
External MCP processes/services can persist their own logs; subprocess code
and the host's own instrumentation, exception rendering or log reconfiguration
are not controlled by these filters. Do not equate this measure with a blanket
privacy guarantee for all third-party libraries or arbitrary host logging.
The emitter inventory and direct root calls must be re-reviewed whenever
the MCP/FastMCP/HTTP transport versions change.

## U-03 — Same-session response recovery, not effect retry

The existing `GuardedStreams` adapter remains single-entry. It cannot
establish a second FastMCP session automatically. The MCP SDK may recover an
interrupted SSE response by sending a GET containing `Last-Event-ID` and the
existing `Mcp-Session-Id` to the **same configured endpoint**. This resumes
receipt of a previously issued request; it does not authorize or send a
second tool call.

The product's HTTP request hook checks the scheme, host, port and full
normalized request path/query on every request. Redirects are disabled not
just at the HTTPX level (`follow_redirects=False`) but also at the SDK's own
redirect budget (`max_redirects=0`). Otherwise MCP SDK 1.30.0 can resend a
POST on a same-origin 307/308, even to the same URL. Configure the canonical
MCP endpoint directly (including any required trailing slash). No redirect
is followed.

The original request's product deadline and approval still apply. Local
cancellation sends a best-effort MCP cancellation notification correlated
to that request. It cannot undo a remote effect already executed, and the
remote peer may ignore cancellation or continue sending data. Transport
recovery GETs may remain active until pending operations/session teardown;
the product does not promise exactly-once execution by an untrusted remote
server or an availability bound before SDK buffering (F-05).

## Verification

The [real wire contracts](../../tests/contracts/test_external_mcp.py) exercise
the managed SDK graph against loopback HTTP and admin-authorized stdio peers:

- Malformed stdio JSON-RPC and child stderr, malformed HTTP JSON-RPC,
  invalid SSE notification and DEBUG tool arguments: synthetic content must
  not reach root logs, direct emitter handlers or child stderr capture;
  positive product metadata remains visible.
- A real SSE POST ends after a priming event. A subsequent GET must carry the
  original session ID and receipt ID and return the original result. Exactly
  one initialization, one approved tool POST and one recovery GET are recorded.
- The live native session cancellation contract covers both JSON and SSE
  recovery: another concurrent call succeeds, only the cancelled request ID
  is notified, a later call succeeds and the original effect POST is not replayed.
- Real 307 redirects to the same URL, a different path and a different query
  are rejected without another effect request.
- [Fresh-process and descriptor tests](../../tests/test_mcp_diagnostics.py)
  verify dotenv independence; stdio null-device behavior is tested for real
  file-backed and notebook stderr in
  [test_agent_mcp.py](../../tests/test_agent_mcp.py).

These are deterministic release regression contracts, not proof of arbitrary
future upstream behavior or remote exactly-once semantics.
