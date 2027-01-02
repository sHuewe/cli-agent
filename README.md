# CLI Agent

cli-agent is a configurable, model-independent agent harness for developing, evaluating, integrating and using agentic AI. It connects language models to MCP tools, Agent Skills, structured and vector-based knowledge, and repeatable multi-step workflows. Use the CLI or local browser UI interactively, automate tasks with the Flow Runner, or embed the runtime through the Python SDK.

[Published releases](https://github.com/sHuewe/cli-agent/releases) · [Companion tools and flows](https://github.com/sHuewe/cli-agent-utils) · [Documentation](docs/README.md)

The v1.2.0 release branch migrates internal model/tool orchestration to Pydantic AI while retaining product-specific security controls and public interfaces. A release branch does not imply that a candidate or stable release has been published.

## Overview

```text
CLI / Web UI / local API / Python SDK / Flow Runner
                         |
                  Agent Runtime
      +------------------+------------------+
      |                  |                  |
  LLM services      MCP / Skills     OKF / vector knowledge
                         |
               optional isolated execution
```

Typical uses include agent-assisted technical work, MCP server and Skill
development, model/tool evaluation, knowledge integration and reusable
agentic workflows. Coding assistance is one possible use, not the primary
architectural constraint. The managed CLI, API and Flow entry points apply
the machine-wide policy. SDK applications have a separate host-application
trust model.


## Quick start

Install an approved published version of the distribution (not the unrelated PyPI package named `cli-agent`):

```console
pipx install "shuewe-cli-agent[web]"
cli-agent
cli-agent --with-os-read --with-web-ui
```

Supported CPython: 3.11–3.14 on Windows x86-64 and Linux x86-64/ARM64. The default local model endpoint is Ollama at `http://localhost:11434/v1`. The current directory is the default workspace. Select a model in the user configuration; remote endpoints require the machine-wide host policy. See [installation and examples](docs/getting-started.md).

## Documentation

| Topic | What it covers |
| --- | --- |
| [Getting started](docs/getting-started.md) | Installation, first run and prompts |
| [Configuration](docs/configuration/README.md) | Admin, user and project settings with tables of defaults and restrictions |
| [Flow Runner](docs/flow/README.md) | Declarative workflows, checkpoints, inputs and step policies |
| [Python SDK](docs/interfaces/sdk.md) | Embedding, phase agents and host trust |
| [CLI, UI, API and A2A](docs/interfaces/README.md) | CLI, browser UI, local API, AG-UI and A2A |
| [MCP tools](docs/mcp/README.md) | Workspace, Data MCP, external servers and approvals |
| [Knowledge and evidence](docs/knowledge/README.md) | OKF, vector retrieval, file/web context and evidence |
| [Skills and sandbox](docs/skills.md) | Skill activation, bindings and approved execution |
| [Security and deployment](docs/security/README.md) | Trust boundaries, enterprise controls, audit and deployment |
| [Architecture and development](docs/architecture/README.md) | Pydantic AI integration, DFDs, tests and release process |

## Configuration and trust boundaries

- [Admin policy](docs/configuration/admin.md): what is permitted by the machine administrator.
- [User configuration](docs/configuration/user.md): runtime, model, tools and optional features.
- [Project configuration](docs/configuration/project.md): workspace-specific overrides; cannot expand admin grants.

Managed CLI/API/Flow entry points enforce machine policy. SDK applications have a separate host-application trust model. Retrieved material and external MCP results are untrusted data. The optional `rag` (ChromaDB) and `lance` (LanceDB) extras are outside the core security baseline and require separate assessment; OKF does not need either. See [security and deployment](docs/security/README.md) and [dependency audit policy](docs/architecture/ci-release.md#dependency-vulnerability-assessment).

English is canonical. Existing detailed guides and historical [German README](README.de.md) remain available; historical security reviews remain unchanged.

## Common entry points

- [Starting the agent](docs/getting-started.md#starting-the-agent)
- [MCP servers and permissions](docs/mcp/README.md)
- [Project-specific browser UI settings](docs/interfaces/web-ui/README.md#project-specific-browser-ui-settings)
- [Optional local browser UI](docs/interfaces/web-ui/README.md#optional-local-browser-ui)
- [Prompt files and templates](docs/getting-started.md#prompt-files-and-templates)
- [Multi-step workflows](docs/flow/README.md)
- [Knowledge and external context](docs/knowledge/README.md)
- [Standalone Pydantic AI EvidenceCapability](docs/knowledge/evidence-capability.md)
- [Agent Skills](docs/skills.md)
- [AI output labeling](docs/security/output-labels.md)
- [Experimental A2A server](docs/interfaces/a2a/a2a-server.md)

Release artifacts include a wheel, source distribution, CycloneDX SBOM and SHA-256 checksums. See [CI and release process](docs/architecture/ci-release.md).
