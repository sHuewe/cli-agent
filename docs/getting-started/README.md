# Getting started

[Documentation](../README.md) · [Project home](../../README.md)

Install the runtime, select a trusted model and grant only the capabilities needed for the task.

- [Configuration reference](../configuration/README.md)
- [MCP tools](../mcp/README.md)
- [Interfaces](../interfaces/README.md)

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
[`src/cli_agent/settings/config.example.toml`](../../src/cli_agent/settings/config.example.toml).
The machine-wide policy example is [`admin_config.example.toml`](../../admin_config.example.toml).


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

