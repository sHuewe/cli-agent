# MCP tools and permissions

[Documentation](../README.md) · [Project home](../../README.md)

MCP connects the agent to tools. Built-in workspace and Data MCP servers retain their specific access boundaries; external servers are governed by administrative policy.

- [OS MCP and workspace access](../mcp-os.md)
- [Data MCP and artifacts](../mcp-data.md)
- [OKF MCP](../mcp-okf.md)
- [Diagnostics and resumption](../mcp-diagnostics-and-resumption.md)
- [Native built-in toolsets](../native-builtin-toolsets.md)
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

