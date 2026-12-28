# Knowledge, context and evidence

[Documentation](../README.md) · [Project home](../../README.md)

Choose explicit read-only knowledge roots, reference contexts and retrieval backends. Retrieved content is untrusted data; evidence validation is not a guarantee of factual correctness.

- [Named Knowledge MCPs (OKF, ChromaDB, LanceDB, external servers and OS)](named-knowledge-mcps.md)
- [OKF](../mcp/mcp-okf.md)
- [SQLite/OKF and optional Chroma vector retrieval](knowledge-vector.md)
- [File context](file-context.md)
- [Web context](web-context.md)
- [Evidence source validation](evidence-source-validation.md)
- [Standalone Pydantic AI EvidenceCapability](evidence-capability.md)
- [Planning and project configuration](../configuration/workspace-project-config.md)

## Knowledge and external context

For new projects, select named MCP sources via [`[knowledge].mcp_servers`](named-knowledge-mcps.md). The following legacy configuration remains supported. An OKF repository is an explicitly selected local read-only knowledge root:

```toml
[okf]
repository = "C:/knowledge/okf/bundle"
max_tool_calls = 25 # default; increase explicitly if needed
max_read_bytes = 2560000
compress_min_chars = 20000
required = true
```

It may be outside the project workspace. The root must contain a readable
`index.md`; discovery does not recurse into unrelated directories. Only
the chosen repository is exposed for OKF knowledge retrieval. The user is
responsible for selecting data that may be shared with the configured model.

Web context is opt-in and subject to configured network permissions:

```powershell
cli-agent --add-web-context "https://docs.example.org/reference" "Summarize changes"
```

More details: [OKF MCP](../mcp/mcp-okf.md), [Vector knowledge](knowledge-vector.md),
[File context](file-context.md), and [Web context](web-context.md).

