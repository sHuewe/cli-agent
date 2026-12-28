# Vector knowledge: named MCPs and standalone indexing

For agent retrieval, configure [named Knowledge MCPs](named-knowledge-mcps.md).
ChromaDB and LanceDB query externally managed stores using configured query
embeddings. They expose read-only search tools; no automatic search or
ingestion executes before the Knowledge model. For Chroma use the optional
`rag` dependency, for LanceDB use `lance`. Existing Chroma collection
embedding metadata (`cli_agent_embedding_provider`,
`cli_agent_embedding_model`, `cli_agent_embedding_endpoint`) must match
the configured query embedder. Chroma PersistentClient is not a physical
read-only handle; publish stable snapshots instead of concurrent writes.

Chroma's optional dependency tree requires separate vulnerability assessment
for restricted deployments; see the [dependency audit policy](../architecture/ci-release.md#dependency-vulnerability-assessment).

## Standalone SQLite/OKF indexing

The previous agent-specific SQLite hybrid retrieval mode was removed.
The standalone RAG CLI/SDK and SQLite index storage remain available as
separate operator-controlled utilities. Indexing and querying are not
registered as agent tools. Index creation reads reachable OKF Concepts,
sends text to the configured embedding service and writes paths,
fingerprints, vectors and metadata to SQLite. The admin network and
credential policies still apply. The SQLite index is not an authorization
boundary; verified document reads enforce the configured repository root.
Use the named OKF MCP, ChromaDB, LanceDB or an external retrieval MCP
for the agent Knowledge phase instead.

## Index setup

For the standalone indexing CLI only, configure the existing OKF repository and SQLite index (do not use these tables in agent runtime configuration):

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
match `[okf].max_read_bytes` used by the standalone indexer (default 2,560,000 bytes).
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
