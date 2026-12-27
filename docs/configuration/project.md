# Project configuration (`.cli-agent/project.toml`)

[Configuration index](README.md) · [User defaults](user.md) · [Admin policy](admin.md)

An optional workspace-local UTF-8 TOML file (max 256 KiB) overlays the selected user file before validation. Only specify differences: nested tables merge by key, arrays replace wholesale, except documented Skills and UI merge rules. CLI launch arguments take precedence where supported. No project setting can expand machine policy. SDK applications select configuration explicitly. The table defaults below are user parser defaults, not automatic resets of inherited values. Omitted values remain inherited.

```toml
[agent]
planning_enabled = true
system_prompt = "system.md"

[ui]
allow_system_prompt_override = true
```

The prompt is a direct child of `.cli-agent/`. Project CSS/templates/icons are trusted host configuration, not a way to render untrusted LLM output. Button visibility is presentation only.

## Model

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `model.provider` | string; `ollama` | Overrides the user value. `ollama` or `openai` (OpenAI-compatible). |
| `model.model` | string; `qwen3.5:9b` | Overrides the user value. Model identifier, nonempty. |
| `model.base_url` | string; `http://localhost:11434/v1` | Overrides the user value. Chat endpoint; Ollama chat uses `/v1`. Admin host policy applies. |
| `model.api_key_env` | string; unset | Overrides the user value. Environment variable name; remote credential grant must match provider and host. |
| `model.timeout` | number; `120` | Overrides the user value. Model request timeout in seconds. |
| `model.headers` | table; empty | Overrides the user value. Extra headers; static Authorization and routing/proxy-sensitive headers forbidden. |
| `model.context_length` | positive integer; unset | Overrides the user value. Optional session context-window guard, not a server context-window setting. |

## Agent

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `agent.timezone` | IANA zone; unset | Overrides the user value. Use process local timezone by default; prompt time only. |
| `agent.system_prompt` | filename; unset | Overrides the user value. Direct child of workspace `.cli-agent/`; nonempty UTF-8, max 256 KiB. |
| `agent.evidence_enabled` | boolean; `true` | Overrides the user value. Enable Evidence and plan tools; false also disables sub-runs. |
| `agent.sub_runs_enabled` | boolean; `true` | Overrides the user value. Enable bounded delegation when Evidence is enabled. |
| `agent.evidence_validation_enabled` | boolean; `false` | Overrides the user value. Enable optional evidence validation phase. |
| `agent.mcp_tool_timeout` | positive finite number; `600` | Overrides the user value. Per-tool MCP timeout (seconds), not total run timeout. |
| `agent.planning_enabled` | boolean; `false` | Overrides the user value. Replace broad initial Knowledge retrieval with adaptive preparation. |
| `agent.max_planning_tool_calls` | nonnegative integer; `10` | Overrides the user value. Planning tool-attempt budget. |
| `agent.max_additional_knowledge_calls` | nonnegative integer; `5` | Overrides the user value. Shared reentry budget; zero disables reentry. |

## Vision

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `vision.enabled` | boolean; `false` | Overrides the user value. Enable image extraction/analysis; explicit false disables legacy VISION_* configuration. Omitting the entire table preserves legacy behavior. |
| `vision.provider` | as model; inherited | Overrides the user value. Override the corresponding effective `model.provider` only for Vision; same validation and policy. |
| `vision.model` | as model; inherited | Overrides the user value. Override the corresponding effective `model.model` only for Vision; same validation and policy. |
| `vision.base_url` | as model; inherited | Overrides the user value. Override the corresponding effective `model.base_url` only for Vision; same validation and policy. |
| `vision.api_key_env` | as model; inherited | Overrides the user value. Override the corresponding effective `model.api_key_env` only for Vision; same validation and policy. |
| `vision.timeout` | as model; inherited | Overrides the user value. Override the corresponding effective `model.timeout` only for Vision; same validation and policy. |
| `vision.headers` | as model; inherited | Overrides the user value. Override the corresponding effective `model.headers` only for Vision; same validation and policy. |
| `vision.context_length` | as model; inherited | Overrides the user value. Override the corresponding effective `model.context_length` only for Vision; same validation and policy. |

## Logging

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `logging.enabled` | boolean; `true` | Overrides the user value. Enable ordinary application logging. |
| `logging.level` | string; `INFO` | Overrides the user value. Application log level. |
| `logging.file` | filename; `cli-agent.log` | Not allowed; user-only. |
| `logging.debug_trace` | boolean; `false` | Overrides the user value. Sensitive local content trace; requires admin `logging.allow_debug_trace`. |
| `logging.max_bytes` | integer; `5000000` | Not allowed; user-only. |
| `logging.backup_count` | integer; `3` | Not allowed; user-only. |

## Telemetry

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `telemetry.enabled` | boolean; `false` | Overrides the user value. Local tracing opt-in; requires admin grant. |
| `telemetry.service_name` | string; `cli-agent` | Overrides the user value. 1–64 ASCII letters, digits, dot, underscore or hyphen. |
| `telemetry.otlp_endpoint` | URL; `http://127.0.0.1:4317` | Overrides the user value. Loopback HTTP(S) URL with explicit port, no path or credentials. |
| `telemetry.sample_rate` | number; `1.0` | Overrides the user value. Sampling fraction 0–1. |

## UI

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `ui.title` | string; `cli-agent` | Overrides the user value. Browser header title. |
| `ui.show_metadata` | boolean; `true` | Overrides the user value. Show workspace/model/MCP metadata. |
| `ui.icon` | string; unset | Overrides the user value. Symbol or project image (`ui/logo.png`); empty hides icon. |
| `ui.default_language` | string; unset | Overrides the user value. Packaged language catalog, currently en/de. |
| `ui.template` | string; unset | Overrides the user value. Project-relative `ui/name.html`; trusted local Jinja template. |
| `ui.theme` | string; `bright` | Overrides the user value. `bright` or `dark`. |
| `ui.stylesheets` | string array; empty | Overrides the user value. Ordered project-relative `ui/name.css` files. |
| `ui.allow_system_prompt_override` | boolean; `false` | Enable authenticated browser-session base prompt editor. Defaults false; does not change policy. |
| `ui.buttons.new_session` | boolean or table; `true` | Overrides the user value. Visibility of new session; no permission change. |
| `ui.buttons.list_sessions` | boolean or table; `true` | Overrides the user value. Visibility of list sessions; no permission change. |
| `ui.buttons.reset_history` | boolean or table; `true` | Overrides the user value. Visibility of reset history; no permission change. |
| `ui.buttons.show_working_context` | boolean or table; `true` | Overrides the user value. Visibility of show working context; no permission change. |
| `ui.buttons.show_evidences` | boolean or table; `true` | Overrides the user value. Visibility of the Evidences tab in LLM Context; no permission change. |
| `ui.buttons.end_session` | boolean or table; `true` | Overrides the user value. Visibility of end session; no permission change. |
| `ui.buttons.language_selector` | boolean or table; `true` | Overrides the user value. Visibility of language selector; no permission change. |
| `ui.buttons.commands.tokens` | boolean or table; `true` | Overrides the user value. Visibility of tokens command; no permission change. |
| `ui.buttons.commands.add_web_context` | boolean or table; `true` | Overrides the user value. Visibility of add web context command; no permission change. |
| `ui.buttons.commands.clear_web_context` | boolean or table; `true` | Overrides the user value. Visibility of clear web context command; no permission change. |
| `ui.buttons.commands.enable` | boolean or table; `true` | Overrides the user value. Visibility of enable command; no permission change. |
| `ui.buttons.commands.disable` | boolean or table; `true` | Overrides the user value. Visibility of disable command; no permission change. |
| `ui.buttons.<button>.visible` | boolean; `true` | Merged independently of label, including across boolean/table representations. |
| `ui.buttons.<button>.label` | string; unset | Merged independently of visibility. |
| `ui.tools."<technical_tool_name>"` | boolean, string or locale-label table; unset | Overrides the user entry per tool; locale tables merge by language. No change to LLM Context, tool permissions or approval behavior. [Examples](../interfaces/web-ui/README.md#tool-call-display-in-the-chat). |

## MCP servers

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `mcp_servers` | array of tables; empty | Replaces entire user array when present. |
| `mcp_servers[].name` | string; required | Field of a replacement array entry. For stdio use the admin trusted profile name; optional main_enabled only. |
| `mcp_servers[].transport` | string; `stdio` | Field of a replacement array entry. For HTTP explicitly set `streamable_http`; omit for stdio. |
| `mcp_servers[].url` | URL; required for HTTP | Field of a replacement array entry. HTTP endpoint; admin host allowlist applies. |
| `mcp_servers[].headers` | table; empty | Field of a replacement array entry. HTTP headers, no static Authorization or routing overrides. |
| `mcp_servers[].config` | table; empty | Field of a replacement array entry. HTTP server configuration metadata. |
| `mcp_servers[].compress_result` | boolean; `false` | Field of a replacement array entry. Enable result compression for HTTP server. |
| `mcp_servers[].compress_min_chars` | nonnegative integer; `8000` | Field of a replacement array entry. Minimum result length for compression. |


## Named Knowledge MCPs

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `knowledge.mcp_servers` | array of unique names; empty | Explicit sources for Knowledge, including OS when independently granted. Empty disables generic Knowledge. |
| `knowledge.max_tool_calls` | integer; `25` | 1–200 tool attempts per Knowledge run. |
| `knowledge.max_context_chars` | integer; `100000` | 1–1000000 characters of delivered retrieval results per run. |
| `mcp_servers[].builtin` | string; unset | Named built-in `okf`, `chromadb` or `lancedb`. Omit for external MCP. |
| `mcp_servers[].main_enabled` | boolean; external true, named built-in false | Include this instance in Main as well as any explicitly selected Knowledge catalog. |
| `mcp_servers[].config` | table; backend-specific | See all [named Knowledge source options](../knowledge/named-knowledge-mcps.md). |

Named sources replace, rather than combine with, legacy `[okf]` and
`[knowledge.vector]`. Project arrays replace inherited lists.

## A2A agents

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `a2a_agents` | array of tables; empty | Replaces entire user array when present. |
| `a2a_agents[].name` | string; required | Field of a replacement array entry. Unique agent name. |
| `a2a_agents[].card_url` | URL; required | Field of a replacement array entry. Agent card discovery endpoint; admin allowlist and same-origin RPC validation. |
| `a2a_agents[].enabled` | boolean; `true` | Field of a replacement array entry. Enable this peer. |
| `a2a_agents[].timeout_seconds` | number; `300` | Field of a replacement array entry. Peer request timeout in seconds. |

## OKF

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `okf.repository` | path; required if table present | Overrides the user value. Explicit read-only repository root containing index.md. |
| `okf.max_tool_calls` | integer; `25` | Overrides the user value. Knowledge MCP tool-call limit. |
| `okf.max_read_bytes` | integer; `2560000` | Overrides the user value. Maximum bytes read. |
| `okf.compress_min_chars` | integer; `20000` | Overrides the user value. Compression threshold. |
| `okf.required` | boolean; `true` | Overrides the user value. Whether Knowledge failures are required failures. |
| `okf.best_effort` | boolean; `false` | Overrides the user value. Enable best-effort retrieval behavior. |
| `okf.structured_selection` | boolean; `false` | Overrides the user value. Enable structured selection. |

## Vector knowledge

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `knowledge.vector.backend` | string; `sqlite` | Overrides the user value. `sqlite` (OKF required) or optional `chroma`. |
| `knowledge.vector.mode` | string; `okf` | Overrides the user value. SQLite only; omit for Chroma. |
| `knowledge.vector.database` | string; `knowledge.sqlite` | Overrides the user value. Database path; for backend-specific semantics see vector guide. |
| `knowledge.vector.collection` | string; `knowledge` | Overrides the user value. Chroma only. |
| `knowledge.vector.provider` | string; `ollama` | Overrides the user value. Embedding provider: `ollama` or `openai`. |
| `knowledge.vector.model` | string; `embeddinggemma` | Overrides the user value. Embedding model identifier. |
| `knowledge.vector.base_url` | string; `http://localhost:11434` | Overrides the user value. Embedding endpoint (not the Ollama chat `/v1` default). |
| `knowledge.vector.api_key_env` | string; unset | Overrides the user value. Embedding credential environment variable name. |
| `knowledge.vector.search_limit` | integer; `5` | Overrides the user value. 1–20 search results. |
| `knowledge.vector.max_files` | integer; `10000` | Overrides the user value. SQLite only; 1–100000. |
| `knowledge.vector.required` | boolean; `true` | Overrides the user value. Require configured vector retrieval. |

## Skills

Skill tool bindings are **additive**, not overrides: a project may define new `skills.tools.<skill>.<tool>` entries, including new tool names for an existing skill. Each entry is validated as a complete binding. If the selected user configuration already defines the same skill/tool identity, any project definition of that identity (even an identical or partial definition) causes configuration loading to fail. Use `skills.disabled_tools` to disable inherited bindings, not to redefine them. Named skill context-file and collection entries, by contrast, are replaced atomically by the project.

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `skills.enabled` | boolean; `false` | Only `false` allowed; cannot enable globally disabled Skills. |
| `skills.paths` | path array; application state `skills/` | Not allowed; user-only. |
| `skills.disabled` | string array; empty | Union with global exclusions. |
| `skills.config.<skill>` | table; empty | Deep merge named context; no authority grant. |
| `skills.context_files.<skill>.<label>` | string or table; empty | Named references replaced atomically. |
| `skills.context_files.<skill>.<label>.path` | string; required in table | Field of a complete replacement reference. Relative slash-separated path; no traversal or wildcard. |
| `skills.context_files.<skill>.<label>.description` | string; unset | Field of a complete replacement reference. Optional description up to 2 KiB. |
| `skills.context_files.<skill>.<label>.mode` | string; `inline` | Field of a complete replacement reference. `inline` or `resource`. |
| `skills.context_collections.<skill>.<label>.directory` | string; required | Named collections replaced atomically. |
| `skills.context_collections.<skill>.<label>.extensions` | string array; required | Field of a complete replacement collection. 1–8 distinct suffixes, e.g. `.csv`. |
| `skills.context_collections.<skill>.<label>.description` | string; unset | Field of a complete replacement collection. Optional description. |
| `skills.tools.<skill>.<tool>.description` | string; required | New binding only; no redefinition of an inherited binding. Nonempty description up to 2048 characters. |
| `skills.tools.<skill>.<tool>.script` | string; required | New binding only; no redefinition of an inherited binding. Fixed installed `scripts/...` path; no execution grant. |
| `skills.tools.<skill>.<tool>.args` | string array; empty | New binding only; no redefinition of an inherited binding. Up to 64 fixed argv entries; whole-value config references only after fixed option. |
| `skills.tools.<skill>.<tool>.parameters` | table; empty | New binding only; no redefinition of an inherited binding. Up to 24 named typed parameter definitions; see next table. |
| `skills.disabled_tools` | string array; empty | Union with global exclusions. |
| `skills.script_execution.<skill>.mode` | string; `both` | May restrict `both` to `generic_only` or `bindings_only`. An inherited restrictive mode may only be retained, not changed. Cannot grant sandbox access. |

## Skill binding parameters

The following fields define parameters of **new project bindings only**. Parameters of inherited user bindings cannot be added, removed or overridden in `project.toml`.

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `type` | string; required | `string`, `integer`, `number`, `boolean`, `array`, `context_file`, `artifact`. |
| `flag` | string; required | Fixed long CLI option, e.g. `--input`. |
| `description` | string; unset | Bounded description, max 1024 characters. |
| `required` | boolean; `false` | Include parameter in required schema. |
| `default` | typed value; unset | Must satisfy parameter schema and argv contract. |
| `items` | string; required for array | `string`, `integer` or `number`. |
| `mode` | string; type-specific | Array: `extend` (default) or `repeat`; boolean: `switch` (default) or `value`. |
| `filename` | string; required for file types | Fixed relative input path. |
| `enum` | array; unset | 1–64 valid scalar values, scalar types only. |
| `minimum / maximum` | finite number; unset | Numeric types only. |
| `min_length / max_length` | integer; unset | Strings and file inputs; 0–4096. |
| `min_items / max_items` | integer; unset | Arrays; 1–64. |

## PDF and output

| TOML key | Type / default | Project behavior |
| --- | --- | --- |
| `pdf.max_pdf_pages` | integer; `100` | Overrides the user value. Maximum PDF pages, 1–2000. |
| `output.ai_label` | string; `none` | Overrides the user value. `none`, `sidecar`, `inline`; admin minimum can raise effective mode. |
| `output.ai_label_position` | string; `end` | Overrides the user value. `start` or `end` for inline labels. |


Binding parameter keys are relative to `skills.tools.<skill>.<tool>.parameters.<parameter>`. Skill roots, logging destinations/rotation and admin capabilities are not project overrides. See [workspace configuration](workspace-project-config.md) for startup behavior, preparation, session editing, and private file handling; see [Skills](../skills.md) for binding merge rules.
