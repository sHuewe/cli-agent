# Architecture and development

[Documentation](../README.md) · [Project home](../../README.md)

The v1.2.0 release branch migrates model/tool orchestration to Pydantic AI. Product-owned security policy and public contracts remain separate from upstream components.

- [Architecture](architecture.md)
- [Data flow diagrams](data-flow.md)
- [Pydantic AI integration and component map](pydantic-ai-integration.md)
- [Native integration](v1.2.0-native-integration.md)
- [Native security components](v1.2.0-secure-components.md)
- [Pydantic AI trust contracts](pydantic-ai-trust-contracts.md)
- [CI and releases](ci-release.md)
- [Migration guide](../configuration/v1.2.0-migration-guide.md)
- [Migration plan (historical)](cli-agent-v1.2.0-migrationsplan.md)
- [Migration acceptance baseline](v1.2.0-migration-baseline.md)
- [Quality evaluations](agent-quality-evaluations.md)


## Development tests

```console
uv sync --frozen --extra dev
uv run --frozen python -m pytest
```
