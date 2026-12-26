# Flow Runner

[Documentation](../README.md) · [Project home](../../README.md)

Use declarative, repeatable workflows rather than an unrestricted model loop when the sequence and output contract are known.

- [Complete flow reference](flow.md)
- [German flow reference (historical)](flow.de.md)
- [Global variables](flow-global-vars.md)
- [JSON relations](flow-json-relations.md)
- [Output validators](flow-output-validator.md)
- [Python script steps](flow-python-script.md)
- [Step tool policy](flow-step-tool-policy.md)
- [Basic example](../../examples/flow-basic/README.md)
- [Nested example](../../examples/flow-nested/README.md)

## Multi-step workflows

`cli-agent-flow` executes deterministic, sequential workflows. Individual
steps can use separate model configurations and workspace access levels
without changing machine-wide policy.

```powershell
cli-agent-flow validate flow.toml --workspace C:\projects\my-project
cli-agent-flow run flow.toml --workspace C:\projects\my-project
```

Per-step tool preapprovals are exact names, just like CLI
`--approve-tool`. `foreach` can expand structured output from a previous
step while keeping workspace and security capabilities under static flow
configuration.

Reusable workflows can live outside the target project. The explicit
`--flow-root` selects a fixed trusted definition directory; the workspace
remains the project-data and output boundary. Root inputs support defaults,
workspace-local TOML/JSON input files and typed CLI overrides.

```powershell
cli-agent-flow run flow/main.toml --flow-root C:\shared\flows --workspace C:\projects\my-project --input-file .cli-agent/flows/main.toml --input language=en --input-json max_items=50
```

Without `--flow-root`, existing workspace-relative definitions continue to
work. Ordinary JSON checkpoint freshness remains the flow author's
responsibility.

See [Workflow guide](flow.md) and [reusable flow definitions](flow.md#reusable-flow-definitions).


## Prompt files and templates

Prompt templates support named variables using `{{var:name}}`. Expansion
is nonrecursive: variable values are inserted once and are not interpreted
again as new template expressions. A leading backslash escapes a literal
placeholder. Templates do not include loops, conditionals, or implicit
environment-variable expansion.

