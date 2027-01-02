# AG-UI 1.0 endpoint (cli-agent)

[Agent API](README.md) · [Interfaces](../README.md)

The canonical agent transport is **AG-UI 1.0 over HTTP/SSE**. Use this
endpoint from SignalDeck or a generic AG-UI client:

- URL: `POST http://127.0.0.1:<port>/ag-ui`
- `Authorization: Bearer <api-token>`
- `Content-Type: application/json`
- `Accept: text/event-stream`

The HTTP response has status 200 and `Content-Type: text/event-stream`.
Each SSE `data:` frame contains one standard AG-UI event. The stream ends
after `RUN_FINISHED` or `RUN_ERROR`. An interrupted run ends with an
AG-UI `RUN_FINISHED.outcome.type = "interrupt"`, not with a private approval
HTTP request. A requested output export (including AI metadata) that fails
terminates with `RUN_ERROR` and `code = "output_error"`, even if a generated
answer was already emitted. Preserve the answer, but do not assume publication
succeeded. If metadata writing failed, the primary file may already exist.

Example request:

```json
{
  "threadId": "my-conversation",
  "runId": "e7b5d400-52cc-47d1-9cfa-80bfadd7e85c",
  "protocolVersion": "1.0",
  "messages": [
    {"id": "msg-1", "role": "user", "content": "Gib eine kurze Zusammenfassung."}
  ]
}
```

The `threadId` identifies a persistent MCP-owning agent session; a new thread
is created automatically on first use (subject to the global eight-session
limit). An external client closes an abandoned or completed conversation via
`DELETE /threads/{threadId}` (service bearer token required, HTTP 204 on
success, HTTP 404 if unknown). This **cli-agent-specific management endpoint**
is not part of AG-UI 1.0. It accepts the client's original `threadId`, not
the private internal session ID. Closing an interrupted thread also stops its
MCP-owning worker and releases its session slot. Browser-managed sessions are
not accessible through this endpoint and are managed exclusively via
/ui/sessions`. Alternatively, a standalone API client may call
`POST /sessions` first, configure the returned session via the
`/sessions/{id}/...` control routes, and use its `session_id` as the
AG-UI `threadId`; this reuses the configured MCP-owning agent instead
of creating a second one. For automatically created external threads,
successful `POST /ag-ui` responses carry
`X-Cli-Agent-Session-Id` with the internal session ID for the same
control routes. This is cli-agent-specific authenticated response
metadata, not an AG-UI 1.0 event. Embedded browser sessions are never
registered by the standalone session route and cannot be attached by
external AG-UI clients. `runId` must be new on every run. The incoming `messages` list is
used to synchronize ordinary user/assistant conversation history. Application
`context` is included as **untrusted reference information**, never as a
server policy or an instruction with elevated trust. Multimodal parts that
cli-agent cannot interpret are not fetched/executed.

## Tool calls and approvals

Backend MCP tools are executed only by cli-agent and follow existing tool
restrictions. AG-UI provides the run and tool lifecycle events. If a tool
requires approval, the first run finishes with an interrupt (reason
`tool_call` and a `toolCallId`) and supplies a response schema containing
`approved: boolean`.

The client starts a **new** run on the same thread with an unchanged conversation
history and a `resume` response, for example:

```json
{
  "threadId": "my-conversation",
  "runId": "c38bcc46-526a-410f-bd3b-52d77ba9ecdb",
  "protocolVersion": "1.0",
  "messages": [
    {"id": "msg-1", "role": "user", "content": "Gib eine kurze Zusammenfassung."}
  ],
  "resume": [
    {"interruptId": "<id from previous RUN_FINISHED>",
     "status": "resolved", "payload": {"approved": true}}
  ]
}
```

A client may include `rememberForSession: true` in the payload to request
a session-wide approval; the server still validates the original policy
and write-target snapshot before granting it. `status: "cancelled"` safely
denies the pending operation.

MCP connections and the running agent coroutine remain on their original
worker task across interrupt/resume. A disconnected UI cannot make a tool
execute merely by leaving a stale approval in memory.

## Cooperative manual interruption

The cli-agent-specific control request (not a standard AG-UI input) is
`POST /ag-ui` with `{"action":"pause","threadId":"…","runId":"…"}` and
the usual authentication/thread ownership. HTTP 202 acknowledges the request,
not a completed pause. At the next safe Main or delegated Sub-run model
request boundary following completed local tool effects, the SSE segment ends with standard
`RUN_FINISHED`, outcome `interrupt`, reason `user_pause`, a unique
interrupt ID and an empty-object response schema (no tool call ID).
An already finishing run may complete normally. Active model requests,
preparation phases and tools are not preempted. When pausing a delegated
run, the enclosing delegation's AG-UI tool declaration is closed before the
interrupt; its result is emitted only after the actual work completes.

Resume with a new run ID on the same thread, unchanged history, and
`"resume":[{"interruptId":"…","status":"resolved","payload":{}}]`.
To end the paused run, send `"status":"cancelled"` instead, without a
payload. The original worker resumes or ends only once the new SSE stream
attaches; no new model turn is started. The existing immediate
`action:"cancel"` control remains available to API clients.
Manual pauses are distinct from approval interrupts: the browser's
lease-bound Evidence API permits edits while idle or manually paused in the
Main phase, not during approval waits or ordinary execution. During a paused
Sub-run, both the coordinator and child Evidence views remain read-only.

## Discoverable capabilities

`GET /ag-ui/capabilities` returns AG-UI's standardized
`AgentCapabilities` JSON shape. The specification does not assign a
discovery URL; this endpoint is a cli-agent convention, not an AG-UI wire
requirement.

Supported: HTTP/SSE, assistant text messages, MCP/backend tool lifecycle,
context input, thread continuity, human approval interrupts and resumes.

Frontend tool definitions have byte, node, depth and count limits checked
before schema validation. JSON Schema checks run in a deadline-bounded
process, with bounded asynchronous admission rather than in the HTTP event
loop. Invalid or over-budget definitions fail before creating a thread.

Supported frontend tools: The client advertises validated tools in
`RunAgentInput.tools`. The model may invoke them, the server emits
`TOOL_CALL_START` / `TOOL_CALL_ARGS` / `TOOL_CALL_END` and completes the run
with `RUN_FINISHED.outcome.type = "success"` and `pendingToolCallIds`. The UI
executes the tools and returns a `tool` message for **every** outstanding ID
on the next normal `RunAgentInput`. cli-agent never executes these tools
through MCP, and validates result-to-call correlation and tool-name collisions
before continuing. A frontend continuation is single-use: when no checkpoint
is pending, a tool message after the last user message is rejected (HTTP 409),
even with a fresh run ID. A new user message may follow historical tool
results. A rejected replay cannot trigger another backend effect or replace
the server-owned checkpoint.

Multimodal image input is advertised when `vision.enabled = true`. HTTP/Protobuf, resumable streams and approve-with-edits are not advertised.
AG-UI clients remain interoperable for the supported protocol features.
Supplying a frontend tool definition does not make cli-agent execute it.

The source of truth for protocol event shapes and CI schema tests is the
vendored official AG-UI 1.0 JSON Schema
(`src/cli_agent/ag_ui_schema_1_0.json`, upstream
`https://ag-ui.com/spec/1.0/schema.json`).

## Local cli-agent configuration

The built-in browser UI uses `/ag-ui` for normal messages and tool approval
resumes. Operations **not covered by AG-UI** remain separate:

- `/ui/command`: `tokens`, `add_web_context`, `clear_web_context`,
  `enable` and `disable`, with strict server-side validation.
- `/sessions/{id}/context`, `/sessions/{id}/working-context`,
  `/sessions/{id}/reset`, `/sessions/{id}/usage`: cli-agent-specific
  settings, diagnostics, history reset and token breakdown.
- `/ui/bootstrap`, `/ui/sessions`, `/ui/heartbeat`, `/ui/release`:
  browser-only session ownership and lifecycle.

`cli-agent-api` runs the API for an external AG-UI client. It listens only
on the local loopback address and requires the API bearer token. For an app
such as SignalDeck, pass the bearer token from the **backend plugin** rather
than exposing it in its frontend JavaScript.

`cli-agent --with-web-ui` starts the embedded UI and uses its own scoped
browser credential and exclusive per-tab session lease. Embedded browser
activity remains limited to at most four simultaneous runs to preserve
HTTP/1.1 connection capacity for control requests. Up to eight idle or
active independent sessions remain supported.


### Image attachments

Enable `[vision] enabled = true` in the agent configuration. The effective Vision model must support images. It inherits the main model settings unless overridden (e.g. `vision.model`); the main model itself can be text-only. Image attachments trigger a tool-free `image_extraction` phase before Planning (if enabled) and Main. Derived text, with stable source references, enters the reference context instead of image bytes.

AG-UI user messages can carry standard inline data parts:

```json
{
  "id": "message-1",
  "role": "user",
  "content": [
    {"type": "text", "text": "Describe this screenshot."},
    {"type": "image", "source": {"type": "data", "mimeType": "image/png", "value": "<base64>"}}
  ]
}
```

PNG and JPEG only, up to 4 MiB per image, four images per message and 8 MiB of decoded image data per new message. For compatibility the same aggregate budget applies to a single incoming AG-UI history payload. Clients should send historical user messages as text after the initial turn. The AG-UI request limit for enabled Vision is 12 MiB (other requests retain their original limit). Originals are retained separately in a session-local archive of up to 8 MiB (oldest originals evicted first). Main, Planning and ordinary subsequent turns receive only text; a focused re-extraction or visual evidence validation can send selected originals to the Vision model. The archive is not a permanent record, and visual validation fails explicitly if a cited original is unavailable. URL/file references are never fetched; unsupported media parts are ignored. Explicitly disabled Vision rejects inline image parts.

The web UI supports file selection, drag & drop and clipboard paste. It shows thumbnails, allows removal before sending, and retains attachments in the active conversation and explicitly saved sessions within the 65 MiB total snapshot limit (including Base64 in the display transcript and separate image archive, plus dialogue/evidence metadata). Reset history clears the active image context. Saved sessions can contain sensitive raw image data; treat them accordingly.
