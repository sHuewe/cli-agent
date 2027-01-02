# User configuration (`config.toml`)

[Configuration index](README.md) · [Project overrides](project.md) · [Admin policy](admin.md)

The default file is created from the packaged [template](../../src/cli_agent/settings/config.example.toml) on first run. State directory: `%LOCALAPPDATA%/cli-agent` if set, otherwise `$XDG_STATE_HOME/cli-agent` if set, otherwise `~/.cli-agent`. `--config` selects another user file. Defaults below describe the parser when a key is absent, not necessarily every value in the example. Unset means omit the key (TOML has no null). Admin policy remains independent.

## Model

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `model.provider` | string; `ollama` | `ollama` or `openai` (OpenAI-compatible). |
| `model.model` | string; `qwen3.5:9b` | Model identifier, nonempty. |
| `model.base_url` | string; `http://localhost:11434/v1` | Chat endpoint; Ollama chat uses `/v1`. Admin host policy applies. |
| `model.api_key_env` | string; unset | Environment variable name; remote credential grant must match provider and host. |
| `model.timeout` | number; `120` | Model request timeout in seconds. |
| `model.headers` | table; empty | Extra headers; static Authorization and routing/proxy-sensitive headers forbidden. |
| `model.context_length` | positive integer; unset | Optional session context-window guard, not a server context-window setting. |
| `model.retry.max_attempts` | integer 1–10; `1` | Total attempts per model request, including the first; 1 disables retries. |
| `model.retry.initial_delay_seconds` | number 0–60; `1` | Delay before the first retry, capped by max_delay_seconds. |
| `model.retry.backoff_multiplier` | number 1–10; `2` | Multiply the delay after each retry. |
| `model.retry.max_delay_seconds` | number 0–300; `10` | Maximum delay between retries. |

The optional `[model.retry]` table applies to model requests in interactive
CLI, Web UI, Agent API and configured SDK/Flow runs, including delegates and
Vision. Only transient failures (including HTTP 408, 429 and 5xx) are retried;
completed tool calls and entire agent runs are never replayed. Explicit
Flow/step or SDK retry policies replace this policy rather than nesting retries.
The separate Vision model inherits the effective retry policy.

## Agent

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `agent.timezone` | IANA zone; unset | Use process local timezone by default; prompt time only. |
| `agent.system_prompt` | filename; unset | Direct child of workspace `.cli-agent/`; nonempty UTF-8, max 256 KiB. |
| `agent.main.system_prompt` | filename; unset | Optional Main-only base prompt; falls back to `agent.system_prompt`. Same file restrictions. |
| `agent.main.exclude_mcp` | array of MCP server names; `[]` | Hide and prohibit these MCP servers in Main only. |
| `agent.main.tool_deferring` | boolean; `false` | Offer a compact authorized-tool catalogue and load full schemas on demand in Main. |
| `agent.main.always_visible_tools` | array of exposed tool names; `[]` | With deferring enabled, immediately expose these permitted tools. |
| `agent.sub_run.system_prompt` | filename; unset | Optional worker-only base prompt; falls back to `agent.system_prompt`. Same file restrictions. |
| `agent.sub_run.exclude_mcp` | array of MCP server names; `[]` | Hide and prohibit these MCP servers in delegated sub-runs only. |
| `agent.sub_run.tool_deferring` | boolean; `false` | Enable independent on-demand schema loading in each delegated worker. |
| `agent.sub_run.always_visible_tools` | array of exposed tool names; `[]` | With deferring enabled, immediately expose these permitted worker tools. |
| `agent.sub_run.tool_description` | string; unset | Append worker capability guidance to the built-in delegation description (max 4000 characters). |
| `agent.planning.output_mode` | `tool`, `prompted`, `native`; `tool` | Structured output transport for Planning. |
| `agent.knowledge.output_mode` | `tool`, `prompted`, `native`; `tool` | Structured output transport for Knowledge. |
| `agent.sub_run.output_mode` | `tool`, `prompted`, `native`; `tool` | Structured output transport for delegated sub-runs. |
| `agent.evidence_enabled` | boolean; `true` | Enable Evidence and plan tools; false also disables sub-runs. |
| `agent.sub_runs_enabled` | boolean; `true` | Enable bounded delegation when Evidence is enabled. |
| `agent.evidence_validation_enabled` | boolean; `false` | Enable optional evidence validation phase. |
| `agent.evidence_compaction.immediate_threshold_bytes` | nonnegative integer; `5120` | Compact recoverable evidence-linked results above this UTF-8 byte size immediately. |
| `agent.evidence_compaction.visible_result_budget_bytes` | nonnegative integer; `32768` | Soft visible tool-result and recall-catalog byte budget. Zero disables budget-based compaction. |
| `agent.evidence_compaction.keep_recent_tool_results` | nonnegative integer; `3` | Protect the newest registered source/recall returns from budget-based compaction. |
| `agent.mcp_tool_timeout` | positive finite number; `600` | Per-tool MCP timeout (seconds), not total run timeout. |
| `agent.planning_enabled` | boolean; `false` | Replace broad initial Knowledge retrieval with adaptive preparation. |
| `agent.max_planning_tool_calls` | nonnegative integer; `10` | Planning tool-attempt budget. |
| `agent.max_additional_knowledge_calls` | nonnegative integer; `5` | Shared reentry budget; zero disables reentry. |

## Vision

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `vision.enabled` | boolean; `false` | Enable image extraction/analysis; explicit false disables legacy VISION_* configuration. Omitting the entire table preserves legacy behavior. |
| `vision.provider` | as model; inherited | Override the corresponding effective `model.provider` only for Vision; same validation and policy. |
| `vision.model` | as model; inherited | Override the corresponding effective `model.model` only for Vision; same validation and policy. |
| `vision.base_url` | as model; inherited | Override the corresponding effective `model.base_url` only for Vision; same validation and policy. |
| `vision.api_key_env` | as model; inherited | Override the corresponding effective `model.api_key_env` only for Vision; same validation and policy. |
| `vision.timeout` | as model; inherited | Override the corresponding effective `model.timeout` only for Vision; same validation and policy. |
| `vision.headers` | as model; inherited | Override the corresponding effective `model.headers` only for Vision; same validation and policy. |
| `vision.context_length` | as model; inherited | Override the corresponding effective `model.context_length` only for Vision; same validation and policy. |

## Logging

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `logging.enabled` | boolean; `true` | Enable ordinary application logging. |
| `logging.level` | string; `INFO` | Application log level. |
| `logging.file` | filename; `cli-agent.log` | Filename under application state `logs/`; bare or `logs/` prefix, no arbitrary path. |
| `logging.debug_trace` | boolean; `false` | Sensitive local content trace; requires admin `logging.allow_debug_trace`. |
| `logging.max_bytes` | integer; `5000000` | Rotating log size. |
| `logging.backup_count` | integer; `3` | Rotating log backup count. |

## Telemetry

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `telemetry.enabled` | boolean; `false` | Local tracing opt-in; requires admin grant. |
| `telemetry.service_name` | string; `cli-agent` | 1–64 ASCII letters, digits, dot, underscore or hyphen. |
| `telemetry.otlp_endpoint` | URL; `http://127.0.0.1:4317` | Loopback HTTP(S) URL with explicit port, no path or credentials. |
| `telemetry.sample_rate` | number; `1.0` | Sampling fraction 0–1. |

## UI

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `ui.title` | string; `cli-agent` | Browser header title. |
| `ui.show_metadata` | boolean; `true` | Show workspace/model/MCP metadata. |
| `ui.icon` | string; unset | Symbol or project image (`ui/logo.png`); empty hides icon. |
| `ui.default_language` | string; unset | Packaged language catalog, currently en/de. |
| `ui.template` | string; unset | Project-relative `ui/name.html`; trusted local Jinja template. |
| `ui.theme` | string; `bright` | `bright` or `dark`. |
| `ui.stylesheets` | string array; empty | Ordered project-relative `ui/name.css` files. |
| `ui.allow_system_prompt_override` | boolean; `false` | Not allowed in user config; project-only. |
| `ui.buttons.new_session` | boolean or table; `true` | Visibility of new session; no permission change. |
| `ui.buttons.list_sessions` | boolean or table; `true` | Visibility of list sessions; no permission change. |
| `ui.buttons.reset_history` | boolean or table; `true` | Visibility of reset history; no permission change. |
| `ui.buttons.show_working_context` | boolean or table; `true` | Visibility of show working context; no permission change. |
| `ui.buttons.show_evidences` | boolean or table; `true` | Visibility of the Evidences tab in LLM Context; no permission change. |
| `ui.buttons.end_session` | boolean or table; `true` | Visibility of end session; no permission change. |
| `ui.buttons.language_selector` | boolean or table; `true` | Visibility of language selector; no permission change. |
| `ui.buttons.commands.tokens` | boolean or table; `true` | Visibility of tokens command; no permission change. |
| `ui.buttons.commands.add_web_context` | boolean or table; `true` | Visibility of add web context command; no permission change. |
| `ui.buttons.commands.clear_web_context` | boolean or table; `true` | Visibility of clear web context command; no permission change. |
| `ui.buttons.commands.enable` | boolean or table; `true` | Visibility of enable command; no permission change. |
| `ui.buttons.commands.disable` | boolean or table; `true` | Visibility of disable command; no permission change. |
| `ui.buttons.<button>.visible` | boolean; `true` | Visibility when using table syntax (also commands). |
| `ui.buttons.<button>.label` | string; unset | Custom label, max 120 characters, no controls (also commands). |
| `ui.tools."<technical_tool_name>"` | boolean, string or locale-label table; unset | Main-chat display only. `false` hides, `true` restores default visible label; string sets a fixed label; locale table overrides translations. [Examples](../interfaces/web-ui/README.md#tool-call-display-in-the-chat). |

## MCP servers

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `mcp_servers` | array of tables; empty | Named external or built-in server selections; unique names. |
| `mcp_servers[].name` | string; required | For stdio use the admin trusted profile name; optional main_enabled only. |
| `mcp_servers[].transport` | string; `stdio` | For HTTP explicitly set `streamable_http`; omit for stdio. |
| `mcp_servers[].url` | URL; required for HTTP | HTTP endpoint; admin host allowlist applies. |
| `mcp_servers[].headers` | table; empty | HTTP headers, no static Authorization or routing overrides. |
| `mcp_servers[].config` | table; empty | HTTP server configuration metadata. |
| `mcp_servers[].compress_result` | boolean; `false` | Enable result compression for HTTP server. |
| `mcp_servers[].compress_min_chars` | nonnegative integer; `8000` | Minimum result length for compression. |


## Named Knowledge MCPs

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `knowledge.mcp_servers` | array of unique names; empty | Explicit sources for Knowledge, including OS when independently granted. Empty disables generic Knowledge. |
| `knowledge.max_tool_calls` | integer; `25` | 1–200 tool attempts per Knowledge run. |
| `knowledge.max_context_chars` | integer; `100000` | 1–1000000 characters of delivered retrieval results per run. |
| `mcp_servers[].builtin` | string; unset | Named built-in `okf`, `chromadb` or `lancedb`. Omit for external MCP. |
| `mcp_servers[].main_enabled` | boolean; external true, named built-in false | Include this instance in Main as well as any explicitly selected Knowledge catalog. |
| `mcp_servers[].config` | table; backend-specific | See all [named Knowledge source options](../knowledge/named-knowledge-mcps.md). |

Legacy `[okf]` and `[knowledge.vector]` are no longer supported for agent retrieval. Project arrays replace inherited lists.

## A2A agents

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `a2a_agents` | array of tables; empty | Explicitly configured peer agents. |
| `a2a_agents[].name` | string; required | Unique agent name. |
| `a2a_agents[].card_url` | URL; required | Agent card discovery endpoint; admin allowlist and same-origin RPC validation. |
| `a2a_agents[].enabled` | boolean; `true` | Enable this peer. |
| `a2a_agents[].timeout_seconds` | number; `300` | Peer request timeout in seconds. |

## Standalone indexing configuration

The standalone SQLite indexing utility can still read its own legacy configuration; see [Vector knowledge](../knowledge/knowledge-vector.md). Agent startup rejects those sections.

## Skills

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `skills.enabled` | boolean; `false` | Enable installed Skills. |
| `skills.paths` | path array; application state `skills/` | User-managed roots; keep outside workspace. |
| `skills.disabled` | string array; empty | Unique excluded skill names. |
| `skills.config.<skill>` | table; empty | Named JSON-compatible context values, 8 KiB per skill, 64 KiB total. |
| `skills.context_files.<skill>.<label>` | string or table; empty | Relative file reference (max 16 per skill). |
| `skills.context_files.<skill>.<label>.path` | string; required in table | Relative slash-separated path; no traversal or wildcard. |
| `skills.context_files.<skill>.<label>.description` | string; unset | Optional description up to 2 KiB. |
| `skills.context_files.<skill>.<label>.mode` | string; `inline` | `inline` or `resource`. |
| `skills.context_collections.<skill>.<label>.directory` | string; required | Explicit relative directory, nonrecursive. |
| `skills.context_collections.<skill>.<label>.extensions` | string array; required | 1–8 distinct suffixes, e.g. `.csv`. |
| `skills.context_collections.<skill>.<label>.description` | string; unset | Optional description. |
| `skills.tools.<skill>.<tool>.description` | string; required | Nonempty description up to 2048 characters. |
| `skills.tools.<skill>.<tool>.script` | string; required | Fixed installed `scripts/...` path; no execution grant. |
| `skills.tools.<skill>.<tool>.args` | string array; empty | Up to 64 fixed argv entries; whole-value config references only after fixed option. |
| `skills.tools.<skill>.<tool>.parameters` | table; empty | Up to 24 named typed parameter definitions; see next table. |
| `skills.disabled_tools` | string array; empty | Disable named bindings/tools. |
| `skills.script_execution.<skill>.mode` | string; `both` | `generic_only`, `both` or `bindings_only`. |

## Skill binding parameters

| TOML key | Type / default | Meaning / constraints |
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

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `pdf.max_pdf_pages` | integer; `100` | Maximum PDF pages, 1–2000. |
| `output.ai_label` | string; `none` | `none`, `sidecar`, `inline`; admin minimum can raise effective mode. |
| `output.ai_label_position` | string; `end` | `start` or `end` for inline labels. |

## Removed or disallowed options

| Key | Behavior |
| --- | --- |
| `network` | Admin-only. |
| `dump_llm_context` | Removed; true is rejected. |
| `logging.log_prompts`, `logging.log_tool_calls`, `logging.log_model_messages`, `logging.log_tool_results` | Legacy false accepted; true rejected. Use explicitly admin-authorized debug trace. |
| `knowledge.vector.source` | Not allowed. |
| `mcp_servers[].command`, `args`, `env` | No user-controlled process launch; stdio is name-only and HTTP cannot supply nonempty launch fields. |

See the [Skills guide](../skills.md), [vector guide](../knowledge/knowledge-vector.md), [debug trace](../security/debug-trace.md) and [UI customization](../interfaces/web-ui/web-ui-customization.md) for examples and runtime semantics. Binding parameter keys are relative to `skills.tools.<skill>.<tool>.parameters.<parameter>`.
