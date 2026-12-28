# OKF MCP Server

The OKF MCP server is a built-in, read-only knowledge server for an Open Knowledge Format (OKF) repository. Configure it as a named MCP and select it for Knowledge explicitly. It is not included in Main by default.

## Configuration

```toml
[knowledge]
mcp_servers = ["docs"]
max_tool_calls = 25

[[mcp_servers]]
name = "docs"
builtin = "okf"
[mcp_servers.config]
repository = "C:/knowledge/okf/bundle"
max_read_bytes = 2560000
```

`repository` may be an absolute path or relative to the configuration file. The OKF root may **intentionally reside outside the project workspace**. This does not extend the workspace OS boundary; OKF is a separate user-selected read-only knowledge source with its own filesystem containment boundary.

On Windows the configured repository and local vector index must use ordinary local-volume paths; UNC shares, mapped network drives, devices, and paths traversing reparse points are rejected before resolution. Use a local copy of remote knowledge sources. POSIX network-mounted filesystems require OS-level egress/mount policy; see [Security](../security/security.md#okf-as-a-separate-local-read-boundary).

After starting the OKF MCP, the resolved repository root is the fixed boundary for all knowledge file accesses. Neither repository content nor the retrieval model can escape it through relative traversal, absolute paths or symlinks. Selecting an external knowledge root is an intended capability, **not** a general grant to access arbitrary files outside that root.

### Security and operational implications of the chosen root

The root selection itself is **not an administratively enforced security policy**. `mcp_servers.config.repository` (for the named OKF source) is ordinary user/project configuration. There is currently no `okf_allowed_roots` list in `admin_config.toml` limiting the selection to centrally approved local directories.

This establishes a deliberately different trust model from workspace OS MCP:

- Workspace OS MCP cannot leave its administratively/host-defined workspace.
- OKF MCP cannot leave the **user-configured** repository root.
- An OKF root outside the workspace expands which local knowledge/Markdown material the agent may read.
- Selected and read OKF content may be passed as reference context to the configured LLM.

This behavior is intentional, both in individually installed and managed deployments. Root selection is an **explicit local data-sharing decision by the user**: configuring `mcp_servers.config.repository` (for the named OKF source) selects a knowledge source whose relevant contents may be provided to the configured LLM. The design assumes users are allowed to provide locally available information as context to their approved LLM themselves. An additional administrator `okf_allowed_roots` allowlist is therefore not planned in the current design.

A tampered or accidentally incorrect user configuration cannot escape the configured root, but can select a **different valid OKF root**. This is not a capability escalation: the selection defines the user-approved knowledge source, and the technical tools remain read-only and bounded to exactly that root.

A configured directory is **not automatically recognized as an OKF repository**. A readable `index.md` must exist directly in its root. This file is the explicit repository marker and entry point to retrieval. Startup **does not recursively search** for nested OKF repositories. If the root `index.md` is missing, the OKF MCP fails closed and exposes no directory or Markdown contents to retrieval.

Even a valid OKF repository does not provide a general-purpose Markdown browser: non-OKF-conforming concept files are not offered as knowledge, and `knowledge_read` refuses them. The model may follow normal OKF navigation from the root `index.md`, or directly request valid repository-relative paths. The MCP containment and OKF document checks apply to every tool call.

A selected server that cannot initialize fails; a configured source not selected for Knowledge or Main is not started.

## Tools

The internal server must expose **exactly two tools**:

| Tool | Function |
| --- | --- |
| `knowledge_index(path=".")` | Return the progressive index of a repository directory. |
| `knowledge_read(path)` | Read a single OKF Markdown document in full. |

Paths are relative to the repository root. Absolute paths, Windows drive paths and `..` are forbidden. Resolved paths must remain inside the fixed repository root, also rejecting symlink/reparse-point escapes. `knowledge_read` only reads Markdown files and additionally rejects multiply hard-linked files.

## Role in the agent

The generic Knowledge phase offers this named MCP alongside any other
explicitly selected sources. The model decides whether to index a directory
or read a document; no implicit root-index call runs in advance. The host
registers only successfully delivered tool returns with run-local `K`
references and validates the final selection against those references.
Selected source text (not summaries or coverage) enters the reference
context and Evidence machinery. See [Named Knowledge MCPs](../knowledge/named-knowledge-mcps.md).

The separate root boundary and read/index limits are enforced by the OKF
MCP itself. Model-supplied paths and repository text are untrusted.
