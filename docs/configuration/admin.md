# Administrative policy (`admin_config.toml`)

[Configuration index](README.md) · [User reference](user.md) · [Project reference](project.md)

Machine-wide policy: `C:\ProgramData\cli-agent\admin_config.toml` on Windows, `/etc/cli-agent/admin_config.toml` on Linux. Missing file uses restrictive defaults. Keep the file and referenced trust material under administrator control. Unknown administrative keys are rejected; user/project configurations do not grant any of these capabilities. Array-of-table entries use TOML `[[...]]`; `[]` in the reference denotes an entry, and `<name>` a user-defined map key, not literal TOML syntax.

See [example policy](../../admin_config.example.toml) and [deployment checklist](../security/company-deployment-checklist.md). Defaults are runtime defaults, not example values (the example opts in to security audit).

## Network

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `network.model_allowed_hosts` | string array; loopback | Allowed model/embedding hosts (localhost, 127.0.0.1, ::1 by default). |
| `network.mcp_allowed_hosts` | string array; loopback | Allowed external HTTP MCP hosts. |
| `network.web_allowed_hosts` | string array; empty | Allowed web-context hosts. |
| `network.a2a_allowed_hosts` | string array; empty | Allowed A2A discovery and RPC hosts. |
| `network.tls_trust[].host` | string; required | Exact host in at least one allowlist. |
| `network.tls_trust[].ca_file` | absolute path; required | Admin-controlled PEM CA bundle. |
| `network.tls_trust[].include_default_cas` | boolean; `true` | Extend default CA trust; false uses only selected CA. |

## Model credentials

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `model.credentials[].provider` | string; required | `openai` or `ollama`. |
| `model.credentials[].host` | string; required | Exact host without scheme or path. |
| `model.credentials[].allowed_api_key_envs` | string array; empty | Permitted environment variable names for provider and host. |

## Web providers

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `web.providers[].type` | string; required | Currently `confluence`. |
| `web.providers[].base_url` | HTTPS URL; required | Provider origin and optional context path, host allowed by web policy. |
| `web.providers[].token_env` | string; required | Environment variable name for PAT. |

## MCP

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `mcp.trusted_servers[].name` | string; required | Unique profile identity. |
| `mcp.trusted_servers[].transport` | string; required | `stdio` or `streamable_http`. |
| `mcp.trusted_servers[].command` | string; stdio required | Absolute executable or exactly `{python}`; no PATH lookup. |
| `mcp.trusted_servers[].args` | string array; empty | Stdio launch arguments; managed placeholders supported. |
| `mcp.trusted_servers[].env` | string table; empty | Stdio environment; reserved workspace variables cannot be configured. |
| `mcp.trusted_servers[].url` | URL; HTTP required | Trusted HTTP server identity and endpoint. |
| `mcp.trusted_servers[].headers` | string table; empty | HTTP extra headers; static Authorization forbidden. |
| `mcp.trusted_servers[].from_env.authentication.bearer` | string; unset | HTTP raw token environment variable name. |
| `mcp.trusted_servers[].trust_instructions` | boolean; `false` | Explicitly trust server-provided instructions. |
| `mcp.trusted_servers[].required_workspace_access` | string; `none` | Minimum capability `none`, `read`, `write`; server not started if insufficient. |
| `mcp.trusted_servers[].auto_approve_tools[].name` | string; required | Exact MCP tool name within trusted server. |
| `mcp.trusted_servers[].auto_approve_tools[].contract_sha256` | string; required | Pinned model-visible contract; generate using `cli-agent admin trust-tool`, review before copying. |

## A2A

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `a2a.credentials[].name` | string; required | Unique agent name. |
| `a2a.credentials[].url` | URL; required | Exact RPC URL, subject to A2A host policy. |
| `a2a.credentials[].from_env.authentication.bearer` | string; required | Raw bearer-token environment variable name. |

## Sandbox

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `sandbox.enabled` | boolean; `false` | Authorize sandbox capability. |
| `sandbox.backend` | string; `docker` | `docker`, `docker-wsl` (Windows), or `remote`. |
| `sandbox.docker_executable` | absolute path; platform default | Local Docker executable; not valid with remote. |
| `sandbox.wsl_distribution` | string; required for docker-wsl | Explicit WSL distribution. |
| `sandbox.wsl_executable` | absolute path; Windows system wsl.exe | Only for docker-wsl. |
| `sandbox.remote.url` | HTTPS URL; required for remote | Approved remote execution endpoint; separate data-disclosure grant. |
| `sandbox.remote.ca_file` | absolute path; required for remote | Admin-controlled CA file. |
| `sandbox.remote.token_file` | absolute path; required for remote | Admin-controlled token file. |
| `sandbox.runtimes.<name>.image` | string; local required | Complete local `sha256:` image ID, not tag; no auto-pull. |
| `sandbox.runtimes.<name>.profile` | string; remote required | Named remote profile instead of image. |
| `sandbox.runtimes.<name>.interpreter` | absolute guest path; `/usr/local/bin/python` | Single Python interpreter; mutually exclusive with interpreters table. |
| `sandbox.runtimes.<name>.interpreters` | table; unset | 1–16 language-to-absolute-guest-executable mappings. |
| `sandbox.runtimes.<name>.timeout_seconds` | integer; `60` | 1–600 seconds. |
| `sandbox.runtimes.<name>.memory_mb` | integer; `512` | 64–8192 MiB. |
| `sandbox.runtimes.<name>.cpus` | number; `1.0` | 0.1–8 CPUs. |
| `sandbox.runtimes.<name>.pids` | integer; `64` | 8–512 process limit. |
| `sandbox.runtimes.<name>.storage_mb` | integer; `64` | 16–512 MiB. |
| `sandbox.skills.<skill>` | string; unset | Map installed skill to approved runtime; max 100 mappings. |
| `sandbox.network_enabled_skills` | string array; empty | Unique explicitly mapped skills allowed network for installed scripts; approval required. Generated code remains offline. |
| `sandbox.code_interpreter` | string; unset | Approved runtime for general generated-code interpreter, independent grant. |

## Logging and telemetry

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `logging.allow_debug_trace` | boolean; `false` | Grant local sensitive trace capability; user/project must opt in separately. |
| `telemetry.enabled` | boolean; `false` | Grant local telemetry export; user/project must opt in. |

## Security audit

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `security_audit.enabled` | boolean; `false` | Enable metadata-only audit stream. |
| `security_audit.revision` | string; `unspecified` | Non-secret deployment policy identifier. |
| `security_audit.remote.enabled` | boolean; `false` | Remote audit export; requires audit enabled. |
| `security_audit.remote.protocol` | string; `otlp-http` | OTLP/HTTP JSON. |
| `security_audit.remote.endpoint` | URL; empty | Collector URL; required when remote enabled. |
| `security_audit.remote.timeout_seconds` | number; `3` | Remote export timeout seconds. |
| `security_audit.remote.ca_file` | absolute path; unset | Optional trusted CA file. |
| `security_audit.remote.token_env` | string; unset | Optional bearer token environment variable name. |

## Output

| TOML key | Type / default | Meaning / constraints |
| --- | --- | --- |
| `output.minimum_ai_label` | string; `inline` | Minimum `none`, `sidecar`, `inline`; cannot be reduced by user/project/CLI/Flow. |


## Operational notes

A host allowlist is not a credential grant. Trusted external stdio MCP launch is administrative only; HTTP MCP may be selected without a trusted profile when no privileged authentication, trusted instructions or persistent preapproval is needed. Use `cli-agent admin inspect-tool` and `cli-agent admin trust-tool` to examine and pin contracts. The latter prints a fragment, never modifies policy. Local sandbox images must already be installed (at most 32 runtime definitions). See [sandbox](../security/sandbox.md), [security audit](../security/security-audit.md), [telemetry](../security/telemetry.md) and [security controls](../security/security-controls.md).
