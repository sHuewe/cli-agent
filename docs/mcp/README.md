# MCP tools and permissions

[Documentation](../README.md) · [Project home](../../README.md)

MCP connects the agent to tools. Built-in workspace and Data MCP servers retain their specific access boundaries; external servers are governed by administrative policy.

- [OS MCP and workspace access](mcp-os.md)
- [Data MCP and artifacts](mcp-data.md)
- [OKF MCP](mcp-okf.md)
- [Diagnostics and resumption](mcp-diagnostics-and-resumption.md)
- [Native built-in toolsets](native-builtin-toolsets.md)
- [Administrative MCP profiles](../configuration/admin.md#mcp)

## External servers and permissions

External HTTP MCP servers can be selected in user configuration if their
hosts are allowed by admin policy:

```toml
[[mcp_servers]]
name = "example"
transport = "streamable_http"
url = "https://mcp.example.org/mcp"
```

Bearer authentication is configured through an identity-bound
`[[mcp.trusted_servers]]` entry in the admin policy, referring to a token
environment variable. Static Authorization headers are rejected.

External stdio MCP servers can only be selected by their administratively
assigned names; their launch executable, arguments, and environment are
controlled by the admin policy. Tools always remain subject to approval
and permission boundaries.

Enable trusted server profiles temporarily:

```powershell
cli-agent --with-mcp compose --with-os-read
cli-agent --with-mcp code-validator --with-os-write
```

Use `--approve-tool server__tool` to preapprove **one exact tool name** for
the current process. It is not a wildcard and does not activate a server
or bypass workspace, network, or administrative restrictions.

Read-only workspace access and write access are separately granted using
`--with-os-read` and `--with-os-write`. File paths in built-in workspace
tools are constrained to the selected workspace.


## Permanent tool auto-approval

Use the admin CLI to inspect an external MCP tool and generate a pinned
approval for its current model-visible contract:

```bash
cli-agent admin inspect-tool example search --workspace /path/to/project
cli-agent admin trust-tool example search --workspace /path/to/project
```

Both commands use the effective user and project configuration, including
`.cli-agent/project.toml` in the selected workspace (the current directory
by default). Use `--config` to select an alternative user configuration
file. Pass the configured server name and the native tool name separately
(e.g. `example` and `search`, not just `example__search`).

Review the description, input schema and generated contract fingerprint.
Copy the generated approval fragment into the matching
`[[mcp.trusted_servers]]` entry in the machine-wide `admin_config.toml`
only after explicitly approving that server identity and tool contract.
The commands never modify the admin policy. If the contract changes,
use `cli-agent admin trust-tool example search --update --workspace /path/to/project`
to compare it against the existing pin and generate a replacement fragment
for manual review.

Permanent approvals are limited to external MCP tools; they do not
override administrative network, server identity or workspace access
restrictions. For servers requiring workspace access during inspection,
explicitly pass `--with-os-read` or `--with-os-write` as required.
See the [administrative policy reference](../configuration/admin.md#mcp).
