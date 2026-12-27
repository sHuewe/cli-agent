# Pydantic AI upstream trust-contract review — v1.2.0

Review input: release branch merge `4e263c04d3a3410b462a04ed02c3a2511a10e314`
(#395), before the mitigation in this PR. This is the follow-up to the Astra
architecture review of `ff833960`, #394 (F-01–F-06) and #395 (executable
trust-boundary contracts). See [integration and data flows](pydantic-ai-integration.md),
[security decisions](v1.2.0-secure-components.md) and the
[contract map](../../tests/contracts/README.md).

**Decision:** retain the current product-owned effect policy and native extension
points. The reviewed upstream execution/IO paths match the intended division of
responsibility, with one confirmed provider header bypass corrected here and a
remaining MCP diagnostics disclosure finding (U-02) to resolve before the affected
enterprise logging profile is accepted. No claim of comprehensive upstream security
or supply-chain certification. Do not remove the protected backends or substitute
native approval for administrative permission based on this review.

## Evidence and reproducibility

This review is of the installed Python implementation, not upstream `main`, marketing
material or a full audit of every dependency. It was made on Linux, CPython 3.12.16,
using dependencies from the migration test environment, with cli-agent source from
this checkout. The paths and line numbers below are **within the indicated installed
packages** (site-packages), not within cli-agent. Re-run the source inspection when a
relevant package changes; do not assume the line numbers or contracts survive an
upgrade. All listed distribution versions matched the reviewed `uv.lock`, SHA256
`fd4d5881d0d2cc588f93c3ff28d6e2e6c15c4b189c4f383d12fefd4199d85313`.
Every hashed `.py` entry in the local installed `RECORD` files of the listed
packages was read and checked against its digest; there were no mismatches or
unhashed `.py` entries. The counts are integrity checks, **not counts of audited
files**. The lock lists one wheel per listed distribution; its hash is an expected
artifact identity, not a measured hash of a downloaded archive. No original wheel
archives were available for independent rehashing, and a local RECORD can itself
be altered. CI #395 passed the built-product-wheel trust contracts on Linux and
Windows; this does not authenticate every upstream artifact reviewed here.

| Distribution | Installed/locked version | Verified Python RECORD entries | Expected wheel SHA256 in lock |
|---|---|---:|---|
| `pydantic-ai` | 2.82.0 | 0 | `d9f6214822eed5dabeaf10604b910c11f7de08097e3f753a4d834a33717e26cf` |
| `pydantic-ai-slim` | 2.82.0 | 553 | `7da52411bdeca2100e89c7e2fe2606c34157e3b96ff60eec320f998051b4d6c4` |
| `pydantic-graph` | 2.82.0 | 14 | `43e3ce7ac122bce5e32448a28f4846a344a51d7cab9eba8cfa991db499712a7b` |
| `pydantic-ai-harness` | 0.82.0 | 523 | `5f6d157b5fa68e22214e40f77965c217d235efd05209ecd174a74cd51c0f08da` |
| `fastmcp-slim` | 3.4.16 | 262 | `fe91999bce5432e684a226b729c6d7725522d8b4fe78e4d33e62bd4096d14b9e` |
| `mcp` | 1.30.0 | 110 | `666edb5009503e1047c9d60346a756f94b261f05cc2625f23d41c728ffc484d0` |
| `openai` | 3.73.0 | 2315 | `5c9aa0ee3dc8c98c69ffd296dd40b9b69dea4473f4443d741829b9b84d71410e` |
| `httpx` | 0.28.1 | 23 | `d909fcccc110f8c7faf814ca82a9a4d816bc5a6dbfea25d6591d6985b8ba59ad` |
| `httpx2` | 2.16.0 | 31 | `fd2c5d7909e8d86fe92d53020c310ca0e4e431b838c207c5754b9bbf0308d49a` |
| `httpcore` | 1.0.9 | 31 | `2d400746a40668fc9dec9810239072b40b4484b640a8c38fd654a024c7a1bf55` |
| `httpcore2` | 2.16.0 | 31 | `5c4358319f2602d984ad93182c9fee5160f22e9da7babdda870a5e7c4e2dc34f` |
| `anyio` | 4.15.1 | 46 | `6152fdbbf9a77fdec97731721bebf7c4c44f7c29b424b0065826173efc7ed101` |
| `logfire` | 6.2.0 | 0 | `4578fd4c90962f24834844c2ced793619348668becf839696c7b6c659bf1f9fe` |
| `logfire-sdk` | 6.2.0 | 260 | `9095f37c5ab7be2f4f819ef54077584287c0f47a2bfec5386be197135383147f` |
| `opentelemetry-api` | 1.45.2 | 30 | `2cbd737377e710ee740d261c94e93fa0f08e6d037c18f17513cc0a2d94479a34` |
| `opentelemetry-sdk` | 1.45.2 | 61 | `ff974ea70ee4f1d51e2ec152db37c2b626c7bf82bb3f7d86114fd8704e7199c6` |
| `opentelemetry-exporter-otlp-proto-grpc` | 1.45.2 | 6 | `8a48d60835e90536846bd82de487bfbd81bccb5a1b3d0fb82edeea17db07395c` |
| `pydantic-settings` | 2.15.0 | 22 | `0ba092c291c94baceb5eff768aa0d56400a457585bc0175925a5a5510303da42` |

`pydantic-ai` and `logfire` are metapackages (zero Python entries); Core code lives
in `pydantic-ai-slim`, Logfire implementation in `logfire-sdk`. `fastmcp-slim`
provides the `fastmcp` module; it is not the separate MCP SDK, and `httpx2` is not
`httpx`. The latter distinction matters: native model chat uses httpx2, while MCP
streamable HTTP uses httpx. This is an inventory of relevant packages, not the full
SBOM or endorsement of all their unused features.

**Release follow-up (tests-dependencies F5):** the product now depends directly
on `pydantic-ai-slim[openai,mcp]==2.82.0` plus the unchanged Harness
`0.82.0`. The table above is historical review evidence, not the current
installation inventory. The full `pydantic-ai` metapackage and its unused
Anthropic, Google, evals, CLI and Logfire SDK extras are no longer required.
The reachable Core/Harness and provider/MCP wheel versions and identities are
unchanged; other retained dependency versions are unchanged. cli-agent's
optional OpenTelemetry export is still supported. The final candidate's lock,
SBOM and installed inventory (not the historical table) determine its actual
dependency baseline.

To repeat the inspection on a clean candidate environment:

```sh
uv sync --frozen --extra dev --extra telemetry
uv pip freeze
uv run --no-sync python -c "import importlib.metadata as m, inspect, pydantic_ai, pydantic_ai_harness, fastmcp, mcp, openai, httpx, httpx2; print([(x.__name__, inspect.getfile(x)) for x in (pydantic_ai,pydantic_ai_harness,fastmcp,mcp,openai,httpx,httpx2)]); print(m.version('pydantic-ai-slim'),m.version('pydantic-ai-harness'))"
uv run --no-sync python -m pytest -q tests/contracts tests/test_native_provider_transport.py tests/test_secure_native_workspace.py tests/test_reusable_native_components.py
```

Compare the resolved versions and exact source in the installed packages against this
record. When acquiring original wheels for a release, verify archive SHA256 against
`uv.lock` using the selected platform wheel; retain the inventory/SBOM, archive
identities and CI evidence for the **actual publication candidate**. No need to
send full libraries, secrets, or live environment contents to an LLM.

## Review of security-relevant reachable code

### TC-A — Native graph and external effects (source supported, product enforced)

- Core `pydantic_ai/toolsets/external.py:15–49`, `ExternalToolset`: marks tools
  external; direct execution raises. `pydantic_ai/tool_manager.py:1597–1621`,
  `execute_tool_call` refuses `kind == 'external'` before normal execution hooks.
- `_tool_execution.py:1722–1955` collects validated external calls in a deferred
  bucket, resolves via the capability handler (awaited via
  `tool_manager.py:1785–1801`) and returns external results. The handler is
  not itself an authorization decision. `capabilities/deferred_tool_handler.py`
  distinguishes a two-argument in-run handler from a token/durable handler; durable
  callbacks can be replayed and must be idempotent. cli-agent uses the first form,
  not durable execution, streaming resume, model-selected capabilities or built-in
  toolsets. Native partial deferral/final-output semantics do not provide a
  transactional all-or-nothing batch.
- Product `ProductPhase.resolve_deferred` / `_dispatch_external` and
  `native/deferred.py` check the full accepted ID/name set/kind before dispatch,
  then claim the batch once **before** awaiting effects. Planning does the same
  with its read-only handler. Repeated or concurrent resolution of the same
  admitted batch fails closed without another effect. Original product arguments, approvals, quotas
  and actual effects never flow through a native local executable tool. Retain the
  external-only catalog and ProjectedModel validation. The native graph can affect
  availability and ordering; no OS sandbox or durable exactly-once guarantee.
- Existing evidence: `test_native_runtime.py` (actual graph, mismatches, argument
  mutation, malformed arguments and transient provider retry after one effect),
  `test_entrypoints.py` (frontend replay), `test_knowledge_and_delegation.py` (child
  isolation). The repeated handler case is protected in one product phase, not across
  an arbitrary external restart.

### TC-B — Standalone native approvals (source supported, host responsibility)

- `_deferred.py:113–158`, `DeferredToolRequests.build_results` rejects extras of
  the wrong ID/kind; partial decisions are allowed. `_agent_graph.py:2132–2177`
  resumes the last model response and rejects overwriting an already present
  result. `_tool_execution.py:1248–1270` and `tool_manager.py:1878–1905` validate
  `ToolApproved.override_args` using the resumed approved context. The same normal
  execution hooks run (`tool_manager.py:996–1005`).
- `toolsets/approval_required.py:16–34` checks `RunContext.tool_call_approved`
  before delegating, rather than storing a persistent grant. It is not a
  permission database: a host can deliberately approve changed arguments or
  resubmit the same old pending history. Native validated args are recalculated;
  nondeterministic host validation hooks can change them. A host must preserve
  immutable approved input and consume its checkpoint once; do not claim durable
  replay prevention. Product does not rely on this standalone path for its effects.
- Protected standalone filesystem checks original spelling and backend identity
  in `before_tool_execute` even on native resume. Standalone MCP tool name scope
  is independently checked in `AuthorizedMCPTools`. These are **trusted host**
  reusable components, not substitutes for product admin config/schema/contract
  hash policies. See real standalone identity, stale-history, denial and override
  tests in `test_reusable_native_components.py`.

### TC-C — Harness filesystem (source supported for selected operations only)

- Harness `pydantic_ai_harness/file_system/_capability.py:264` builds the named
  toolset. `_toolset.py:735–779` registers only selected functions; `780–824`
  `_scope` wraps the supplied backend, resolves cwd/realpath through it, and
  caches by workspace identity. `845–965` checks normalized and real paths and
  routes metadata/reads through that workspace. Direct and native Agent forms of
  the selected five tools share implementation:
  - `read_file` / `_read_file_tool`, `_read_file`: 1028–1125.
  - `write_file` / `_write_file_tool`, `_write_file`: 1184–1324.
  - `edit_file`, `_edit_file`: 1348–1490.
  - `list_directory`, `_list_directory`: 1493–1558.
  - `create_directory`, `_create_directory`: 2388–2448.
- Core `workspaces/workspace.py:585–603`: native `SupportsFilesystem` takes
  precedence; shell-backed filesystem is an alternative only for a backend that
  supports commands. `665–708` normalizes as text (not containment!) and delegates
  to filesystem operations. No host-cwd filesystem fallback was found in the
  above selected operations; exceptions are converted/re-raised by `_recoverable`
  (583–606), not retried through a different backend. Native read may return
  binary bytes on other backends; the protected backend limits UTF-8 bytes and
  the capability rejects binary results. Direct calls also validate before native
  normalization; no general shell or search subprocess is enabled here.
- `ProtectedWorkspaceBackend` implements filesystem only, uses the product path
  policy, bounded descriptor reads and product writes. `SecureFileSystem` and
  capability reject original absolute/traversal spelling before the normalizer
  can erase it. Do not widen with `LocalWorkspace`, `SupportsCommands`, raw
  `FileSystem`, or unchecked per-run workspace. Native checks explicitly do not
  close concurrent symlink swaps; product does not claim protection against a
  malicious concurrent host mutator. Metadata/write TOCTOU, OS process isolation,
  protected entry configuration and explicit approval are still product/host
  duties. Tests: five-operation denying backend and actual hardlink/junction tests
  in `test_secure_native_workspace.py`; standalone read-only/foreign-workspace
  and swapped-link tests in `test_reusable_native_components.py`.

### TC-D — Harness Skills (source supported for snapshot loader)

- `pydantic_ai_harness/skills/_capability.py:524–548,593–641`, `Skills.load`,
  requires explicit library or run workspace, then loads each configured source.
  `_loader.py:432–511,613–722` resolves, lists, and reads via that workspace;
  `SkillDefinition.render` (157–180) substitutes text, does not execute scripts.
  Libraries read via a separate supplied workspace do not expose its directory as
  a run workspace. Product passes one immutable virtual `/skills` snapshot and
  `read_files=False`, then calls only `load` and `render`; it does not register
  native script/shell capabilities or automatic host discovery.
- No host-read fallback found in these loader paths (host-default library and
  arbitrary `Skills` compositions are outside scope). Resources, activation,
  approval and sandbox routing remain product-owned. Trusted skill instructions
  can still direct already granted capabilities; they cannot create a grant.
  `test_native_skill_loader_uses_read_only_snapshot_not_host_skill` verifies
  actual native render plus denied host access and mutation.

### TC-E — Native model provider/transport (source supported after U-01 correction)

- Core `providers/openai.py:314–334` and `providers/ollama.py:115–132` retain the
  supplied `AsyncOpenAI`, bypassing default client construction. `models/ollama.py`
  47–95 inherits the chat implementation, with a cloud-profile adjustment. The
  actual `models/openai/_chat_model.py:487–513,578–654` calls
  `self.client.chat.completions.create`; `models/_sdk_retries.py:23–` uses the
  supplied SDK client (or a copy with changed retry options if explicitly set).
  cli-agent gives no retry overrides, disables SDK retry and retries only the
  provider request itself through its bounded product policy.
- `_chat_model.py:886–906` maps function tool name, arguments, and ID to the
  native part, without turning malformed argument text into a valid empty dict.
  The product only promises identity/argument preservation from the provider
  parser onward, not bytes ignored or changed by the SDK parser. The model's
  separate URL/media branches can download remote content independently of the
  OpenAI client (`_map_image_url_item`, `_map_content_item`, 1536–1688). They are
  **not** authorized by an injected client: cli-agent constructs only validated
  `BinaryContent` (PNG/JPEG/WebP) and text, never URL or uploaded-file objects.
  Future URL/media inputs and native built-in tools require separate review.
- `openai/lib/_client_auth.py:676–761` retains explicit base URL/key and HTTP
  client but also imports ambient organization/project/admin credentials and
  arbitrary `OPENAI_CUSTOM_HEADERS`. The latter violated the old guard (U-01).
  `openai/_base_client.py:636–815,2006–2064` builds headers/body on the supplied
  HTTP client, then sends it; `httpx2/_client.py:1877–1882` awaits the request hook
  before sending to transport. `httpx2/_transports/default.py:275–324,368–400`
  passes the TLS context to the pool and request to transport; `_config.py:24–47`
  preserves an explicitly supplied SSL context. No independent chat client found
  on this selected path. Product uses a bounded transport, no proxies/redirects,
  exact origin and API path, explicit identity encoding and response size bounds.
- Fix U-01: `_PolicyOpenAI` supplies fixed JSON encoding defaults, and the final
  guard reconstructs headers exclusively from configured values and trusted
  protocol constants; sets authority and content length from the request and
  configured credential exactly, omitting authorization without a grant. No
  OPENAI_* environment mutation to toggle headers per request (concurrency).
  This is deliberately tied to the nonstreaming JSON chat path, not a generic
  OpenAI client used for other APIs. Explicit configured custom headers still
  work. Tests include both providers, fresh process, actual HTTP wire, wrong
  proxy, redirect/cap and both Vision paths. Keep the tests with future upgrades.

### TC-F — MCP connection/session (source supported, nuanced reconnect and open U-02)

- Core `pydantic_ai/mcp.py:1482–1554` enters the supplied FastMCP client and
  collects init metadata; `1588–1600` delegates discovery to `client.list_tools`.
  `include_instructions=False` is not equivalent to erasing `instructions`:
  product separately treats returned instructions as untrusted context. FastMCP
  `client/client.py:467–532,534–610,686–711` uses the supplied `ClientTransport`,
  one background session and nested connection reuse. The product's guarded
  transport refuses new `connect_session` attempts and discards callback kwargs;
  pagination and tool count are checked in `BoundedMCPClient`, then product
  validates schemas/metadata/identity. Dispatch calls the original SDK raw session,
  bypassing FastMCP result transforms, task invocation and trace metadata injection.
- MCP SDK `mcp/shared/session.py:240–314` reserves `_request_id` and response
  stream synchronously, before first await; removes its waiter in `finally`.
  Supports cli-agent's `CancellableClientSession` correlation assumption for
  concurrent requests on one session. Best-effort notification is not rollback,
  nor guaranteed delivery; timeout and cancellation are distinct.
- `mcp/client/streamable_http.py:619–690` uses supplied httpx client without
  constructing another, and 355–418 sends one JSON-RPC POST then parses result.
  **SSE resumption is different from reconnecting a native MCP session**:
  `_handle_sse_response` and `_handle_reconnection` (420–511) can issue a GET with
  `Last-Event-ID` to resume the same response, mapping to original request ID.
  No repeated tool POST found in that branch. Product same-origin guard remains
  in the path. Do not document a blanket "no reconnect/network requests after
  disconnection" promise; real SSE resume/loss is not exercised by the JSON-only
  loopback peer in #395. Verify this separately for deployments that need it.
- `mcp/client/stdio/__init__.py:33–69,106–130` merges SDK-default OS-specific
  environment (e.g. HOME, PATH, SHELL, USER; Windows includes system/user paths)
  with supplied env, rather than replacing it exclusively. Explicit credential
  channels and absolute/admin-owned launch commands remain necessary. These
  inherited values are trusted operator-provided process configuration, not
  sandbox isolation; approved stdio peers execute with host rights.
- Existing real stdio/HTTP tests in `test_external_mcp.py` cover discovery,
  pagination, revocation and cancel correlation. Transport preparse buffering
  and exception logging (U-02) are separate residuals; `aread()` precedes
  JSON validation (407–408). Do not use post-parse quotas as memory limits.

### TC-G — Observability and implicit behavior (bounded evidence, not global guarantee)

- Core `agent/__init__.py:2299–2315,4292–4297` resolves instrumentation; explicit
  false disables default instrumentation unless the host supplies an overriding
  instrumented model/capability. `native/factory.py` explicitly sets false and
  controls the model/capability composition. `_display.py:305–319,415–459` and
  `_version_check.py:55–102` show that first-run banner can start background
  version HTTP checks; installed-package heuristics are not security controls.
  `native/__init__.py` sets `PYDANTIC_AI_NO_BANNER`,
  `PYDANTIC_AI_NO_VERSION_CHECK` and `FASTMCP_CHECK_FOR_UPDATES` before normal
  imports. Pre-instrumented or already imported SDKs in a foreign host process
  remain trusted host behavior, not a process-wide enforcement guarantee.
- FastMCP `settings.py:20,115–129`, `fastmcp/__init__.py:17–25` loads ambient
  settings and by default a cwd `.env`, configures logging at package import.
  The adapted connection bypasses its own auth and task/transport construction;
  arbitrary import-time settings and log handlers are not controlled by setting
  `Agent.instrument=False`. Treat process config/working directory as a trust
  boundary; review disabling automatic dotenv loading for cli-agent without
  breaking standalone trusted host use. No new egress or credential send was
  demonstrated from this configuration path in this review.
- SDK debug/logging and subprocess stderr are independent of Pydantic AI tracing.
  The provider process probe covers controlled egress with CPython socket events,
  not kernel/subprocess/native egress; real OTLP test covers a permitted local
  collector and marker-free product spans. No proof of every dependency logger,
  global exporter, OpenTelemetry auto-instrumentation or retention policy. U-02
  is specifically **outside** the existing metadata-only product audit rules.

## Local verification of this PR

The targeted ambient-header test failed on the reviewed release input for both providers,
then passed after the correction. The expanded source suite (native provider, model
clients, protected workspace and reusable components, native graph, external MCP and
network/audit contracts) passed **175 tests, 2 platform/profile skips** on Linux/Python
3.12.16. Six targeted provider/wire/process tests also passed with Python `-O`
(80 deselected; expected pytest optimization warning). CI will independently
run Linux/Windows source and wheel contracts.

## Findings and disposition

| ID | Status / priority | Evidence and consequence |
|---|---|---|
| U-01 | **Fixed in this PR**, high for credential-isolated installations | `OPENAI_CUSTOM_HEADERS` overrides SDK bearer auth even with an explicit authorized key and guarded client. Same variable can inject arbitrary metadata, cookies, Host/forwarding/framing headers; allowlisted TCP destination alone is insufficient to identify virtual host or credential. Before the fix a real loopback test failed for **both** OpenAI and Ollama (observed synthetic ambient bearer instead of configured bearer). Corrected at SDK encoding and final request boundary without replacing native model implementation. No credentials sent outside loopback during testing. The test also checks Host, framing, custom/configured headers and no-auth case. This is a cli-agent integration issue, not an alleged upstream vulnerability: SDK intentionally supports ambient configuration. |
| U-02 | **Open**, P1 before enterprise metadata-only logging acceptance | MCP SDK `mcp/client/streamable_http.py:399–418` calls `logger.exception` with a Pydantic validation exception for invalid JSON-RPC shape. A targeted invocation of the actual `_handle_json_response` with synthetic malformed result confirmed the marker appears in the library log with an ordinary error-level handler. A peer can therefore cause raw malformed data to reach third-party diagnostic logging if collected; no claim it reaches the product security-audit sink or a remote collector. Follow-up: real malformed HTTP and stdio peers, isolate/sanitize SDK log records including exception/stack payloads and stderr in managed execution, positive metadata-only events, preserve trusted host logging ownership, retest redaction and cancellation. The short probe exercised the SDK parser directly, not the entire managed graph. Do not waive this as merely a DoS issue. |
| U-03 | **Open verification**, P2 | Distinguish same-session SSE result resumption from a new connection/tool call; add real SSE loss/resume receipt test if this transport is in scope. Source indicates GET-based recovery, no repeated POST in reviewed branch. Review FastMCP dotenv/import logging configuration as part of U-02. |

Reproduce U-02 without real services or secrets (run in the locked venv):

```python
import asyncio, io, logging
import anyio, httpx
from mcp.client.streamable_http import StreamableHTTPTransport

async def probe():
    captured = io.StringIO()
    handler = logging.StreamHandler(captured)
    logger = logging.getLogger("mcp.client.streamable_http")
    logger.addHandler(handler)
    logger.setLevel(logging.ERROR)
    marker = "SYNTHETIC_MALFORMED_MCP_SECRET"
    send, receive = anyio.create_memory_object_stream(1)
    try:
        async with send, receive:
            transport = StreamableHTTPTransport("http://127.0.0.1:1/mcp")
            await transport._handle_json_response(
                httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": marker}), send
            )
            print(type(await receive.receive()).__name__, marker in captured.getvalue())
    finally:
        logger.removeHandler(handler)

asyncio.run(probe())  # observed ValidationError True; no network request
```

This review is deliberately narrow; dependency-wide logging hardening and actual
artifact provenance should not be inferred from this PR's provider change. Local
Windows/WSL/Docker/remote isolation, hostile concurrent mutation and actual upstream
archive verification remain separate release/deployment evidence. Re-run Astra
against the updated product and the selected reviewed source excerpts and retain its
report with the final candidate. Keep `main` untouched until release acceptance.
