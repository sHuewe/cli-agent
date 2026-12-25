# Local debug trace

The debug trace is an opt-in diagnostic recording of the agent's logical
execution. It is independent of the application log, its logging level and
the metadata-only security audit (including the remote audit exporter).
**Treat trace files as confidential.** They can contain source code, documents,
personal data and secrets embedded in prompts and tool data.

## Enable explicitly

The managed CLI, API/Web UI, Flow and A2A server require an explicit grant in
the machine-wide `admin_config.toml`:

```toml
[logging]
allow_debug_trace = true
```

The default is false, including when there is no admin configuration. The
grant alone does not start recording. In the normal `config.toml` or the
workspace's `.cli-agent/project.toml`, request:

```toml
[logging]
debug_trace = true
```

Project values override global values, so a project can explicitly disable
a globally enabled trace (or request it when globally disabled). Neither
file can grant the administrative capability. Alternatively, request a
trace for the CLI invocation:

```sh
cli-agent --workspace ./workspace --debug-trace "Investigate the configuration"
cli-agent --workspace ./workspace --with-web-ui --debug-trace
cli-agent-api --workspace ./workspace --debug-trace
```

The CLI switch requests tracing independently of the project value; it
cannot override the administrative grant. When denied, the request is
ignored with a warning and no trace is written. Restart running agents
after changing the administrative policy. For Flow and A2A execution, use
the configuration; each executed agent/step gets its own session trace.
The SDK uses its trusted host policy, e.g.:

```python
from cli_agent.settings.config import LoggingConfig
# On an AgentBuilder:
builder.with_admin_config(allow_debug_trace=True)
builder.with_project_config(logging=LoggingConfig(debug_trace=True))
```

An explicit SDK project configuration follows the SDK's existing precedence
rules (not implicit workspace overlay). A trusted host application can
record its own data independently; the CLI policy does not constrain arbitrary
Python code.

## Trace contents and storage

Each live agent session creates a new file under
`<workspace>/.cli-agent/traces/YYYY-MM-DD_HH-MM-SS_<session-id>.jsonl`.
Timestamps are UTC; every JSON record contains a format version, session ID,
sequence number, timestamp, event type and event data. Flow traces also
record the step/iteration identifier when available. Model requests
and responses are correlated by call ID and phase; tool requests, original
MCP responses, model-visible results and approvals use the tool call ID.

Events include:

- User messages and preceding conversation history, session lifecycle and resets.
- Logical LLM messages, tool schemas, model responses, reported token usage,
  duration and errors (Planning, Knowledge, Main, delegated sub-runs,
  evidence validation, cleanup and tool-result compression).
- Knowledge observations, diagnostic snapshots and final answers.
- MCP calls/results before and after host transformation, internal evidence,
  skill, sandbox and A2A tool activity, frontend results, approval requests
  and decisions, and local copies of security-event metadata.

The trace is not a wire capture: HTTP authorization headers, model endpoint
credentials and environment variables are not deliberately collected.
Recognized binary image attachments and MCP binary blocks are omitted;
arbitrary secrets or binary data embedded as text in tool/model payloads
cannot be reliably detected. Provider-internal retries and subprocess or
remote-agent internals are not recorded by the parent agent; their visible
requests/results are. No deterministic replay is guaranteed.

A file is exclusively created (0600 on POSIX); symlink/junction destinations
are rejected and the trace directory is Git-ignored. This does not secure
already tracked files or protect against an administrator or host processes
with broader access. On Windows, secure the workspace with OS ACLs.
Built-in workspace MCP access excludes the private trace directory. The
file has a 64 MiB cap; on reaching it recording stops with a truncation
event. A failed write stops recording without changing tool outcomes.
There is no automatic upload or retention/deletion job; delete completed
trace files manually under your organization's retention policy, and
exclude them from backups and support bundles unless specifically approved.

The CLI reports activation; the browser UI remains unchanged.
Normal application logging can be disabled or set to DEBUG without
changing whether a debug trace is recorded.

## Migration and context dumps

The old `log_prompts`, `log_tool_calls`, `log_model_messages` and
`log_tool_results` user options were removed. Old false entries are
accepted for migration; true entries are rejected with an explicit
migration message rather than silently expanding selective logging into
a full trace. Use `debug_trace = true` only after review.

As of v1.2.0 the root-level `dump_llm_context` feature and its separate JSON
files have been removed. An old `false` entry remains accepted; an old
`true` entry is rejected with a migration message. It never silently enables
the trace. Request `[logging].debug_trace = true` explicitly with the
administrative grant. Existing legacy files are not automatically deleted,
read, or modified by cli-agent; remove them under your retention policy.
Saved sessions, user-requested output/artifact files, Flow checkpoints and
external telemetry remain distinct features and have their own controls.

The SDK option `dump_file_prefix` is replaced by `trace_step`, an optional
logical correlation label (not a path or filename).
