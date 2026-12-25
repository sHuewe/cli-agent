# Optional OKF and Chroma knowledge retrieval

## Externally managed ChromaDB in the agent's Knowledge phase

The agent can search an existing ChromaDB without configuring OKF. The
collection is created and populated externally; cli-agent does **not** ingest,
split, embed, modify or delete document chunks. Only query embeddings are
computed at retrieval time.

**Security scope:** The Chroma integration is outside the v1.1 core security
baseline because its dependency tree has unresolved vulnerability findings.
It remains available for compatibility and requires separate assessment
before use in restricted deployments. SQLite/OKF retrieval does not require
the extra. See the [dependency audit policy](../architecture/ci-release.md#dependency-vulnerability-assessment).

Install the optional `rag` extra in the **same Python environment as cli-agent**. For a complete local CLI/API installation with the Web UI and ChromaDB:

```shell
pipx install '.[web,rag]'
```

Alternatively, when using an existing Python environment, install `cli-agent[rag]` with pip or `uv sync --extra rag` in the project checkout.

Configure `config.toml`:

```toml
[knowledge.vector]
backend = "chroma"
database = "/data/knowledge/chroma"
collection = "knowledge"
provider = "ollama"
model = "embeddinggemma"
base_url = "http://localhost:11434"
search_limit = 5
required = false
```

`database` is a Chroma PersistentClient **directory**, not a SQLite file.
Relative database paths resolve relative to the config file. The collection
must already exist and contain precomputed embeddings, full chunk texts and
optional `source`/page/section metadata. Externally managed collection metadata
may declare `cli_agent_embedding_provider`,
`cli_agent_embedding_model`, `cli_agent_embedding_endpoint`; these are
validated against the configured query embedding provider/model/endpoint.
Different embedding spaces with identical dimensions are **not** interchangeable.

For authenticated remote embedding services, set `provider = "openai"`,
`base_url`, `api_key_env`, and explicitly allow the host and key variable in
the admin policy. Credentials are never loaded from Chroma metadata.

At agent startup, Chroma is opened for retrieval. In the Knowledge phase,
the agent receives a bounded initial semantic search containing **complete
chunks** with IDs, source, metadata and distance. A separate retrieval-model
step selects useful hits through host-generated selection tokens and may
issue further `vector__knowledge_search` queries. Only host-verified selected
chunks are passed to the main agent as **untrusted reference data**. The
usual `knowledge_reentry__request_additional_knowledge` path also works.
No OKF files or navigation tools are required.

If `required = true`, missing indexes or retrieval errors block the run.
With `required = false`, failures disable the optional knowledge source.
The backend is read-only at the **cli-agent API level**, but Chroma
`PersistentClient` itself is not a physical read-only handle; publish
stable externally written snapshots rather than writing to the same database
while an agent reads it.

The original SQLite/OKF hybrid configuration remains available and unchanged:
`[okf]` plus `[knowledge.vector]` with `mode = "okf"` and no `backend`
(or `backend = "sqlite"`). If both OKF and Chroma are configured, Chroma is
used as the configured vector Knowledge source; OKF is not used for the Chroma
selection subloop.

---



The existing OKF-only mode remains unchanged if `[knowledge.vector]` is absent:
no embedding service, index or additional Python dependency is required.

## Retrieval modes

| Mode | Configuration | Strategy |
| --- | --- | --- |
| OKF only | `[okf]` | Root index followed by LLM-controlled OKF navigation |
| Hybrid | `[okf]` and `[knowledge.vector]` with `mode = "okf"` | Automatic candidate search over reachable OKF Concepts, then OKF navigation |

The initial vector search is performed **before** the retrieval LLM is invoked.
Subsequent searches may be requested using the knowledge-only `knowledge_search`
tool. Vectors identify candidate files; the retrieval model must explicitly read
and select documents using host-issued selection tokens. Knowledge remains
untrusted data. Main-agent tools are never made available to the retrieval loop.

## Trust boundary: offline indexing versus LLM execution

**Creating or updating a vector database is a separate, explicitly initiated
local CLI operation. It is not part of the LLM agent/Knowledge-Loop trust
boundary.** Run `cli-agent-rag init-vector-db` or `update-vector-db` from a
shell. Neither command is registered as an MCP tool or exposed to the
Knowledge-Loop or main LLM. The LLM cannot trigger indexing, choose arbitrary
source directories, alter the index, or re-embed documents through these
read-only retrieval interfaces.

The boundary has two distinct phases:

1. **Offline indexing (operator-controlled):** The CLI validates an explicitly
   supplied OKF root, walks reachable OKF links, reads Concepts, and sends
   their text to the configured embedding service. It then writes an SQLite
   index holding only paths, SHA-256 fingerprints, vectors, and model metadata.
   Any remote embedding endpoint therefore receives source text during
   indexing; host allowlisting and credential policy still apply. The
   indexing process is not an LLM agent and interprets no document text as
   instructions.
2. **Runtime retrieval (LLM-controlled selection, host-enforced reads):**
   The agent opens the existing SQLite index read-only. The initial semantic
   lookup is automatic, without LLM involvement. The Knowledge-Loop can
   request further read-only searches and reads; the host validates read
   paths, source fingerprints and OKF tool/navigation rules. Retrieved text
   is untrusted reference data. Only host-issued selection tokens for
   successfully read Concepts can be passed to the main agent.

The main agent's bounded `request_additional_knowledge` function **only
repeats runtime retrieval**, never indexing. Database creation and update
remain external operator actions. SQLite search results are candidate
locators, not access grants or trusted instructions.

**Operational limitations:** The runtime must have access to the original OKF
root and the same embedding model/provider and vector dimension used when
building the index. An OKF root selected by the user may be outside the
workspace; this is deliberate and may cause its text to be sent to the
configured embedding service. Rebuilding after changes in the OKF navigation
graph is recommended even when individual Concept files did not change;
the index itself is not an authorization or policy boundary. Separate
security review is required before deploying an external vector store.

## Index setup

Configure the existing OKF repository and optional vector index:

```toml
[okf]
repository = "C:/knowledge/my-okf"

[knowledge.vector]
mode = "okf"
database = "C:/knowledge/indexes/my-okf.sqlite"
provider = "ollama"
base_url = "http://localhost:11434"
model = "embeddinggemma"
required = true
```

Build the database explicitly using `cli-agent-rag init-vector-db` or
`cli-agent-knowledge index --config C:/config/cli-agent.toml`.
Only reachable, validated OKF Concepts are indexed. The standalone RAW
file-folder mode has been removed. Index building remains a separate offline
operator action, never an LLM tool.

The database is created temporarily and atomically replaced after success.
Changed or removed documents are filtered using their source fingerprints.

## Embeddings

Ollama uses `POST /api/embed`; OpenAI-compatible services use
`POST /embeddings` at the configured `/v1` API base URL. Both use the
existing HTTP client; no additional Python package is required. No GPU is
required for the client. CPU-vs-GPU requirements depend on the embedding host.

The model host must be allowed by the existing administrative model-host
policy. For an authenticated external OpenAI-compatible endpoint, the chosen
`api_key_env` must additionally be allowed by the matching model-credential
rule. Credentials are never written into the SQLite index or config.
Be aware that remote embeddings send indexed source content to that endpoint.

## Storage and security

The initial backend is SQLite, using exact cosine similarity between embedding
vectors. No FTS5 index or source / chunk text is persisted. SQLite stores only
concept paths, SHA-256 source fingerprints, vectors and index metadata
(including the embedding model and dimension). Multiple vectors may map to
one OKF Concept; the best chunk similarity ranks each Concept. The index can
still contain information inferred from embeddings; protect it accordingly. SQLite
is not an authorization boundary. Reads are restricted to the configured
source root, validated against the index and performed by read-only
knowledge tools. Symlink and hardlink aliases are rejected.

The store implementation is isolated from the Knowledge-Loop and Embedding
Provider, so a future Qdrant/Postgres/OpenSearch adapter can be added
without changing the public Knowledge-Tool contracts. Such an adapter would
need its own server policy, authentication, scoping and query isolation.

The main agent also offers `knowledge_reentry__request_additional_knowledge`
when knowledge is available. It launches a separate Knowledge-Loop using the
same retrieval mode and uses the configured `[agent].max_additional_knowledge_calls` budget (default five per user turn, shared with adaptive preparation when enabled). See [workspace project configuration](../configuration/workspace-project-config.md#adaptive-preparation-optional).
Repeated normalized questions are rejected. Retrieved data never becomes
trusted system instructions.

## Standalone RAG CLI

`cli-agent-rag` is a separate command with expandable subcommands. To create
or replace a SQLite vector index from a selected OKF repository without
modifying the agent configuration:

```shell
cli-agent-rag init-vector-db \
  --okf-repo "C:/knowledge/my-okf" \
  --embedding-model "embeddinggemma" \
  --sqlite-file "C:/knowledge/indexes/my-okf.sqlite"
```

The default embedding provider is Ollama at `http://localhost:11434`.
Specify an alternative endpoint with `--base-url`. For an OpenAI-compatible
embedding API, use `--provider openai --base-url https://host.example/v1`,
optionally adding `--api-key-env NAME` (and the required administrative
credential allowlist). `--max-files N` limits indexed OKF Concepts. `--max-read-bytes N` must
match `[okf].max_read_bytes` used by the runtime (default 2,560,000 bytes).
The effective limit is stored in index metadata and checked at runtime.

The SQLite output must reside outside the OKF repository. It is generated
through the same validated OKF traversal, embedding provider and SQLite
indexer as `cli-agent-knowledge index`. The existing command stays available;
future RAG-specific management operations can be introduced as new
`cli-agent-rag` subcommands.

## Incremental updates

After an initial `init-vector-db` run, use identical repository, embedding
provider/model, and output database arguments with `update-vector-db`:

```shell
cli-agent-rag update-vector-db \
  --okf-repo "C:/knowledge/my-okf" \
  --embedding-model "embeddinggemma" \
  --sqlite-file "C:/knowledge/indexes/my-okf.sqlite"
```

The command requires an existing, compatible schema-v4 index. It computes
SHA-256 fingerprints for all currently reachable OKF Concepts and:
- retains the existing stored vectors for unchanged Concepts;
- embeds only changed or newly reachable Concepts;
- excludes deleted/unreachable Concepts from the new index.

The replacement database is assembled next to the old index and atomically
published only after all necessary embeddings succeed. Changed documents are
read and embedded one at a time; only paths and hashes are retained during
the initial scan. If a changed document changes again while indexing, the
update aborts without replacing the existing database. A no-change run does not
rewrite the database or call the embedding endpoint. Changes to the embedding
model/provider, normalized endpoint URL or vector dimension require `init-vector-db` to rebuild.
The summary reports added, changed, unchanged, and removed Concept counts.


## Index identity and stale-result bounds

The database records the normalized embedding base URL in addition to model,
provider, dimension and the effective OKF read limit. Runtime retrieval and incremental updates reject a
different endpoint, even if the model name and vector dimension match. This
prevents mixing unrelated embedding spaces. Existing schema-v2 and schema-v3 indexes must
be rebuilt with `init-vector-db`.

Runtime retrieval validates a bounded over-fetch set (up to 100 candidate
Concepts, and normally at most five times `search_limit` with a minimum of
10). This avoids unbounded original-file reads when an index is stale.
Some valid lower-ranked results may be omitted if too many higher-ranked
Concepts are stale; run `update-vector-db` in that case.

## Verified source reads

Offline indexing and runtime fingerprint checks read OKF Concepts through
bounded file descriptors. On POSIX, directory traversal uses no-follow
semantics so replacing a validated path with a symlink cannot redirect the
embedding input. Only valid OKF Concept markdown is accepted; the same
frontmatter rules and configured byte limit apply to the source content.
