# Named Knowledge MCP sources

[Knowledge](README.md) · [Configuration](../configuration/README.md)

Knowledge is a separate agent run. Explicitly select which MCP instances it
may use; it decides when and how to query them. Without a configured source,
there is no Knowledge run or Knowledge reentry tool. With Planning enabled, Planning requests focused
Knowledge runs through its reentry tool; it does not receive the source tools.
Main can request additional Knowledge subject to the existing shared reentry
budget. A source may also be enabled in Main independently.

## Example

```toml
[knowledge]
mcp_servers = ["docs", "tickets", "os", "wiki"]
max_tool_calls = 25
max_context_chars = 100000

[[mcp_servers]]
name = "docs"
builtin = "okf"
[mcp_servers.config]
repository = "/knowledge/okf"

[[mcp_servers]]
name = "tickets"
builtin = "lancedb"
[mcp_servers.config]
database = "/knowledge/lance"
table = "tickets"
source_column = "source"
search_limit = 5
[mcp_servers.config.embedding]
provider = "ollama"
model = "embeddinggemma"
base_url = "http://localhost:11434"

[[mcp_servers]]
name = "wiki"
main_enabled = false
# stdio launch profile named wiki must exist in the admin configuration
```

The same `[[mcp_servers]]` definitions can be used in user or project config.
Names identify instances, not implementations: configure multiple instances of
the same built-in with different repositories, tables or embedding settings.
Relative local source paths resolve against the selected user/SDK configuration
file's directory (workspace for configless SDK); absolute paths allow explicit
external Knowledge roots. Use absolute paths to avoid ambiguity with project
overlays.

## Built-ins

| Key | OKF | ChromaDB | LanceDB |
| --- | --- | --- | --- |
| `builtin` | `okf` | `chromadb` | `lancedb` |
| `config.repository` | required | — | — |
| `config.database` | — | existing persistent directory | existing local directory |
| `config.collection` | — | required | — |
| `config.table` | — | — | required |
| `config.search_limit` | — | 1–20; default 5 | 1–20; default 5 |
| `config.max_read_bytes` | 1–2560000; default 256000 | — | — |
| `config.max_index_entries` | 1–500; default 50 | — | — |
| `config.id_column` | — | — | default `id` |
| `config.text_column` | — | — | default `content` |
| `config.vector_column` | — | — | default `vector` |
| `config.source_column` | — | — | optional source label |
| `config.embedding.provider` | — | required: `ollama` or `openai` | same |
| `config.embedding.model` | — | required | required |
| `config.embedding.base_url` | — | required | required |
| `config.embedding.api_key_env` | — | optional, admin credential policy | same |

Install optional dependencies with `pip install 'shuewe-cli-agent[rag,lance]'`
(or only `[rag]` for ChromaDB, only `[lance]` for LanceDB).
OKF requires no extra. Both vector extras are outside the core security
baseline and are covered by separate [advisory dependency audits](../architecture/ci-release.md#dependency-vulnerability-assessment); assess and approve the actual deployment before use. ChromaDB and LanceDB perform vector search on an
existing collection/table using the configured query embedding model. Ingestion,
chunking, index construction and embedding compatibility are the responsibility
of the database producer. LanceDB requires a vector column matching the query
embedding dimension, string or integer IDs, and text values. ChromaDB additionally
checks the configured collection's existing embedding metadata as described in
[vector knowledge](knowledge-vector.md). Neither built-in exposes mutation tools.
A configured source which fails to initialize is an error.

## Tool scope and source references

- Named built-ins default to `main_enabled = false`; ordinary external MCPs
  default to true. Use `main_enabled = true` to make a named built-in available
  directly in Main, or false to isolate an external MCP to Knowledge.
- OS is not declared as a custom MCP. As before, grant workspace access via
  `--with-os-read` or `--with-os-write` (SDK: `workspace_access`). Only if
  `"os"` is also in the Knowledge list does Knowledge share that connection,
  restricted to local listing, searching, reading and file information. It
  cannot use OS writes or image analysis. It shares the ordinary workspace
  root and exclusions; a separate Knowledge subdirectory scope is not supported.
- External MCPs use the existing admin/network/approval policies, tool
  allowlists and disabling controls. Selecting an MCP for Knowledge does not
  grant new permissions or guarantee that arbitrary external tools are
  read-only. Administrators should provide suitable read-only profiles.
- Knowledge sees unique `K1`, `K2`, … references for successfully delivered
  tool responses. The host checks the selection against issued references and
  transfers the actual delivered results, not LLM-generated summaries as facts.
  In Main/Planning, selected content enters the existing context-source and
  Evidence machinery; summaries and coverage remain advisory. During reentry,
  only selected source records are retained in the Evidence snapshot; empty
  selections never receive a source reference. Named Knowledge does not apply
  LLM result compression because the delivered text is the source snapshot.

## Migration from the removed runtime modes

Remove old `[okf]` and `[knowledge.vector]` runtime tables; agent startup
rejects these settings with a migration message. Use named `okf`,
`chromadb`, or `lancedb` definitions instead. For old OKF, move
`repository` and `max_read_bytes` into `mcp_servers.config`, and the
call limit into `knowledge.max_tool_calls`. For Chroma, move database,
collection and search_limit into `mcp_servers.config` and embedding
provider/model/base_url/api_key_env into `mcp_servers.config.embedding`.
The old `required`, `best_effort`, `structured_selection` and OKF
compression options no longer control retrieval. Selected sources must
initialize successfully. The runtime has no special SQLite hybrid retrieval
path; existing standalone indexing and RAG CLI/SDK remain available.
The public SDK `KnowledgeOutput` now uses the same `source_refs`, `summary`,
`coverage` and `open_questions` fields as managed Knowledge. The host checks
unique, actually delivered source references and computes the retrieval
payload. The historical SDK output shape is rejected; see the
[Knowledge SDK migration](../configuration/v1.2.0-migration-guide.md#knowledge-sdk-contract).
