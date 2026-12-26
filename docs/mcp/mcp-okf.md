# OKF MCP Server

The OKF MCP server is a built-in, read-only knowledge server for an Open Knowledge Format (OKF) repository. Unlike ordinary MCP servers, it is not included in the main phase through `[[mcp_servers]]`; it is enabled separately through `[okf]`.

## Configuration

```toml
[okf]
repository = "C:/dev/knowledge/okf/bundle"
max_tool_calls = 25
max_read_bytes = 2560000
compress_min_chars = 20000
required = true
```

`repository` may be an absolute path or relative to the configuration file. The OKF root may **intentionally reside outside the project workspace**. This does not extend the workspace OS boundary; OKF is a separate user-selected read-only knowledge source with its own filesystem containment boundary.

On Windows the configured repository and local vector index must use ordinary local-volume paths; UNC shares, mapped network drives, devices, and paths traversing reparse points are rejected before resolution. Use a local copy of remote knowledge sources. POSIX network-mounted filesystems require OS-level egress/mount policy; see [Security](../security/security.md#okf-as-a-separate-local-read-boundary).

After starting the OKF MCP, the resolved repository root is the fixed boundary for all knowledge file accesses. Neither repository content nor the retrieval model can escape it through relative traversal, absolute paths or symlinks. Selecting an external knowledge root is an intended capability, **not** a general grant to access arbitrary files outside that root.

### Security and operational implications of the chosen root

The root selection itself is **not an administratively enforced security policy**. `[okf].repository` is ordinary user/project configuration. There is currently no `okf_allowed_roots` list in `admin_config.toml` limiting the selection to centrally approved local directories.

This establishes a deliberately different trust model from workspace OS MCP:

- Workspace OS MCP cannot leave its administratively/host-defined workspace.
- OKF MCP cannot leave the **user-configured** repository root.
- An OKF root outside the workspace expands which local knowledge/Markdown material the agent may read.
- Selected and read OKF content may be passed as reference context to the configured LLM.

This behavior is intentional, both in individually installed and managed deployments. Root selection is an **explicit local data-sharing decision by the user**: configuring `[okf].repository` selects a knowledge source whose relevant contents may be provided to the configured LLM. The design assumes users are allowed to provide locally available information as context to their approved LLM themselves. An additional administrator `okf_allowed_roots` allowlist is therefore not planned in the current design.

A tampered or accidentally incorrect user configuration cannot escape the configured root, but can select a **different valid OKF root**. This is not a capability escalation: the selection defines the user-approved knowledge source, and the technical tools remain read-only and bounded to exactly that root.

A configured directory is **not automatically recognized as an OKF repository**. A readable `index.md` must exist directly in its root. This file is the explicit repository marker and entry point to retrieval. Startup **does not recursively search** for nested OKF repositories. If the root `index.md` is missing, the OKF MCP fails closed and exposes no directory or Markdown contents to retrieval.

Even a valid OKF repository does not provide a general-purpose Markdown browser: non-OKF-conforming concept files are not offered as knowledge, and `knowledge_read` refuses them. Additional documents and directories are reached only through normal OKF navigation from the root `index.md`, following explicitly offered `internal_links` and indices.

With `required = true`, the task does not continue if the knowledge phase cannot start or fails. With `required = false`, the main phase may proceed without OKF context. This includes mistakenly configuring an ordinary directory that is not a valid OKF repository.

## Tools

The internal server must expose **exactly two tools**:

| Tool | Function |
| --- | --- |
| `knowledge_index(path=".")` | Return the progressive index of a repository directory. |
| `knowledge_read(path)` | Read a single OKF Markdown document in full. |

Paths are relative to the repository root. Absolute paths, Windows drive paths and `..` are forbidden. Resolved paths must remain inside the fixed repository root, also rejecting symlink/reparse-point escapes. `knowledge_read` only reads Markdown files and additionally rejects multiply hard-linked files.

## Role in the agent

The OKF tools are not offered to the normal main agent. Instead, a separate retrieval run takes place before task execution:

```text
User request
    |
    v
knowledge_index(".")
    |
    v
Separate LLM retrieval loop <-> knowledge_index / knowledge_read
    |
    v
Validated selection of read concepts
    |
    v
Main phase with selected OKF context
```

Retrieval receives only the separately registered OKF tools. Workspace OS, HTTP MCP, Compose, validators and all other external tools are absent and have no route in the Knowledge tool set. The agent also accepts the internal OKF MCP only when it exposes **exactly** `knowledge_index` and `knowledge_read`; any extra tools cause startup of the Knowledge phase to fail.

The agent itself loads the root index. The retrieval model then chooses which offered links to follow, subject to additional deterministic restrictions:

- Exactly one OKF tool call per model response.
- Repeated identical successful calls are not executed again.
- A path is allowed only if previously offered by the root index or a result's `internal_links`.
- `not_found` is allowed only after reading at least one concept.
- Tool-call and concept-read limits bound the run.

## Selection using agent tokens

Every successfully read concept receives a random selection token generated by the agent. The retrieval model may return only previously issued tokens, preventing selection of unread repository paths or invented concept IDs.

The agent validates the final retrieval response. On valid selection, it transfers the full original contents of the chosen concepts into the knowledge payload. During the main phase that payload is provided as part of the transient **untrusted reference context**. The original current user request remains a separate `user` message.

## Trust boundary

OKF documents remain untrusted reference data regardless of storage location. Instructions embedded in documents must not be interpreted or executed as system or user instructions.

Security therefore does not depend on retrieval-model compliance alone. Deterministic guarantees include:

- Knowledge tools cannot escape the OKF repository root fixed at startup.
- The Knowledge run has only `knowledge_index` and `knowledge_read`.
- Follow-up paths must have been offered previously by the repository.
- Only concepts actually read can be selected with agent tokens.
- Selected OKF material gains no privileges in the main phase and remains untrusted reference context.

Even the internal OKF MCP server's `instructions` are subordinate to the central Knowledge rules and are not a separate security boundary.


### Navigation and recovery

Links to existing `index.md` files are offered as directory paths with
`next_tool=knowledge_index`. Follow the normalized path and tool in the
structured result rather than copying the original Markdown link. Missing
or unsafe links do not grant navigation permissions.

Knowledge tool-result compression preserves the structured navigation and
metadata; only the prose content can be summarized. The original verified
Concept text remains the source for final selection.

After four consecutive tool-request rounds without a successful Knowledge
call, the agent stops retrieval and requests selection from already read
Concepts. If none were read, it reports incomplete retrieval rather than
claiming that no matching knowledge exists. The host-initiated root index
call is included in SDK tool lifecycle events and optional argument tracing.


### Model-facing navigation references and outcomes

The Knowledge agent receives run-local references such as `N12` and uses
`{"ref":"N12"}` with the offered navigation tool. The actual MCP server
still accepts repository-relative paths; the host resolves and validates
references before invoking it. References do not transfer between Knowledge
runs, and do not bypass the tool allowlist or file safety checks.

Recent unsuccessful calls and a bounded list of unvisited references are
available during recovery. The standard no-progress limit still applies.
A final selection enclosed in one JSON code fence is normalized and validated
against the existing selection contract.

Each active OKF retrieval logs `knowledge_run_finished` at INFO (selected or
not applicable), WARNING (not found or incomplete), or ERROR (failed), with
a reason, read/selected counts, successful calls, unsuccessful rounds and
elapsed time. No document text or prompt is included in this summary.

Set `best_effort = true` in `[okf]` (or `OkfConfig(best_effort=True, ...)`)
to return an explicit incomplete-retrieval result to the Main Agent instead of
raising when no supporting selection was obtained. Default is false; server
startup, transport and other execution failures are not suppressed by this
option. Partial results from recovered selections are marked incomplete.

For providers that support native JSON schema output, opt in with
`structured_selection = true` in `[okf]`. Only tool-free selection and
selection-repair calls request native JSON. OpenAI-compatible endpoints and
Ollama use their respective schema formats; an HTTP 400 or 422 rejection
disables this optional format for the current Knowledge run and falls back
to validated text selection. No other transport error is suppressed.
The completion log also identifies the initial or reentry phase.


### Coverage and focused follow-up research

All Knowledge backends (OKF, hybrid, Chroma) report the same additive
handoff fields: `coverage` (complete/partial/unknown), `covered_aspects`,
and up to eight prioritized `open_questions` with reasons. These are
model assessments, not verified evidence or instructions. The runtime
separately supplies `termination_reason` and `retrieval_incomplete` from
the technical outcome. Reaching a tool, concept or context budget triggers
final selection of already registered sources and reporting of remaining
gaps. Legacy selections without these fields remain valid with unknown
coverage; deterministic fallback never fabricates a coverage assessment.

The Main Agent may use the existing
`knowledge_reentry__request_additional_knowledge` tool for a material gap,
including a suggested question from a preceding retrieval. It should
validate relevance against the actual task and other available evidence.
Reentry supplies the focused question, bounded original request and
previously selected source identifiers (OKF paths or Chroma chunk IDs).
Previously selected material may still be read again for navigation or
verification. Identifiers are deduplicated and bounded; actual source
content is not copied into the new Knowledge context. The source catalog
is reset at the next regular question or history reset. No new configuration
is needed. Existing reentry limits remain in force. Strict required retrieval
behavior remains unchanged for the initial invocation. For focused reentry
(including adaptive planning), an incomplete selection caused by a retrieval
limit or selection recovery returns a structured tool result with
`status: "incomplete"` and the Knowledge payload, even when the backend is
required. It preserves any selected source texts, warnings, termination
reason, and advisory coverage/open questions. If no source was selected,
the gap report is not registered as an evidence source. A valid negative
selection is not replaced with arbitrary previously read concepts. Genuine
execution failures still follow the existing error path.

The default OKF tool budget is 25 calls per Knowledge invocation. The default
additional Knowledge limit is five per user request (initial retrieval plus
up to five focused follow-ups). Explicit overrides remain supported; the
main-loop tool budget and Chroma-specific limits are unchanged.

Configure the additional Knowledge limit under `[agent]` in user `config.toml`
or workspace `.cli-agent/project.toml`, e.g. `max_additional_knowledge_calls = 10`.
The default is five; zero disables additional retrievals. With planning enabled,
this is the shared total budget for Planning and Main. With planning disabled,
the automatic initial Knowledge invocation remains separate. An explicit SDK
`max_additional_knowledge_calls` override takes precedence over loaded config.
