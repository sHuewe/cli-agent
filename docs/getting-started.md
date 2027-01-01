# Getting started

[Documentation](README.md) · [Project home](../README.md)

Install the runtime, select a trusted model and grant only the capabilities needed for the task.

- [Configuration reference](configuration/README.md)
- [MCP tools](mcp/README.md)
- [Interfaces](interfaces/README.md)

## Requirements and installation

Supported Python versions: CPython 3.11–3.14, on Windows x86-64 and Linux
x86-64/ARM64. These targets have prebuilt wheels for the security-critical
RE2 dependency. CI also tests Windows and Linux.

For an approved published version from PyPI, install the distribution `shuewe-cli-agent` with pipx:

```powershell
pipx install "shuewe-cli-agent[web]"
```

This package name is distinct from the unrelated PyPI package `cli-agent`. All five command names and the Python import package `cli_agent` remain unchanged. If migrating an earlier local `cli-agent` pipx installation, uninstall that distribution before installing the renamed package to avoid conflicting console scripts. For reproducible or managed deployments, pin an approved published version; a release branch does not imply publication.

For an editable local installation on Windows:

```powershell
py -m pip install pipx
py -m pipx ensurepath
py -m pipx install --editable .
```

The standard user configuration is created on first run at
`%LOCALAPPDATA%\cli-agent\config.toml` on Windows. Model selection, MCP
servers, and optional capabilities are configured there.

The sample configuration is
[`src/cli_agent/settings/config.example.toml`](../src/cli_agent/settings/config.example.toml).
The machine-wide policy example is [`admin_config.example.toml`](../admin_config.example.toml).


## Starting the agent

By default, the current directory is used as the workspace:

```powershell
cd C:\projects\my-project
cli-agent
cli-agent --config config.toml
cli-agent --with-os-read --with-data
```

`--with-data` alone enables the deterministic calculator. Tabular data
operations additionally need workspace read or write access. They support
common formats including Markdown, JSON, CSV, TSV, and JSONL/NDJSON.

The Data MCP keeps table-producing results in temporary session artifacts.
The model receives bounded metadata and previews rather than entire raw
datasets, along with verified artifact paths.


## Prompt files and templates

Prompt templates support named variables using `{{var:name}}`. Expansion
is nonrecursive: variable values are inserted once and are not interpreted
again as new template expressions. A leading backslash escapes a literal
placeholder. Templates do not include loops, conditionals, or implicit
environment-variable expansion.


## Named experiment exports

For repeatable terminal CLI experiments, use a unique name:

```powershell
cli-agent --model gpt-oss:20b --with-data --debug-name exp_a "Analyze phase L2"
```

This creates `.cli-agent/debug/exp_a/` inside the selected workspace:

| File | Content |
|---|---|
| `config.json` | Effective configuration after user/project merging and CLI overrides (including model, agent roles and MCP selection). Literal header and environment values and known credential fields are redacted; environment variables are not resolved. |
| `llm_context.json` | The same message and tool snapshots as LLM Context in the UI: Main, Planning, Knowledge, every Sub-Run, Evidence Validation and Cleanup, including tool discovery metadata. Image payloads are omitted as in the UI. |
| `tokens.json` | Structured token and request statistics per phase and sub-run, plus the exact text of the `tokens` command. |
| `result.md` | Final answer, with the same AI output labeling policy as `--output` (and metadata sidecar if applicable). |
| `cli-agent-<pid>.log` and rotations | Copies of this process's available configured log files after agent shutdown; no files are copied when normal logging is disabled. |

An explicit `--output` still writes to its usual destination in addition to
`result.md`. A terminal interactive invocation exports the latest regular
turn on exit, just like the UI's latest-run diagnostics.

The effective `config.json` is written before the model client and agent are
initialized. `llm_context.json` and `tokens.json` are refreshed at phase
boundaries (including the beginning and end of each sub-run) and immediately
before model requests, independent of `--debug-trace`. Both documents contain
`debug_checkpoint` with the event, timestamp and sequence; matching sequences
identify the same checkpoint. Each file is replaced atomically. Only the
latest checkpoint is retained, not a series of full-history copies. This adds
local snapshot IO in named debug runs only.

On normal exit, failure or cooperative interruption, a final snapshot and
available process logs are exported. A hard process kill cannot execute that
finalizer: the last completed checkpoint and the configuration remain
available, while the newest logs may still reside in the original configured
log directory. If a log copy fails (for example, because an external program
holds a file open), the CLI issues a warning and preserves any successful
answer and normal output. `result.md` is only written for a successful final answer.
The option is not supported with `--with-web-ui`.

**Sensitive diagnostics:** `--debug-name` requires the existing administrative
`[logging] allow_debug_trace = true` grant. It does not enable the separate
JSONL debug trace; use `--debug-trace` as well if desired. Export files can
contain prompts, tool data and private configuration values. Keep them local,
do not commit or publish them, and protect the workspace. The debug directory
is ignored by Git and blocked from built-in workspace MCP access. A name
must be a portable basename and the experiment directory must not already
exist, so repeated experiments cannot silently overwrite one another.
