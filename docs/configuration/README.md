# Configuration

[Documentation](../README.md) · [Project home](../../README.md)

Three separate configuration files control selection and authorization. The project is a partial user overlay; administrative policy remains a separate enforcement boundary.

- [Admin — all policy options](admin.md)
- [User — all runtime options](user.md)
- [Project — all overrides and restrictions](project.md)
- [Workspace configuration and planning](workspace-project-config.md)
- [Project language policy](project-language.md)
- [v1.2.0 migration guide](v1.2.0-migration-guide.md)
- [User example](../../config.example.toml)
- [Admin example](../../admin_config.example.toml)

## Configuration and trust boundaries

The ordinary user `config.toml` or workspace `.cli-agent/project.toml` selects **what to use**.
The machine-wide `admin_config.toml` limits **what is permitted**. A user
configuration cannot override network allowlists, credential rules,
administrative MCP profiles, or other protected policy settings.

The admin policy is read from a fixed location:

- Windows: `C:\ProgramData\cli-agent\admin_config.toml`
- Linux: `/etc/cli-agent/admin_config.toml`

No admin file is required for local development. Without one, the default
policy restricts model and HTTP MCP access to localhost, disables web access
and external stdio MCPs, and grants no automatic approval for external tools.

On Windows, an administrator can create the policy using:

```powershell
Set-ExecutionPolicy RemoteSigned -Scope CurrentUser
.\scripts\setup-admin-config.ps1 -LlmHost "llm.example.org"
```

Model example:

```toml
[model]
provider = "openai"
model = "MODEL_NAME"
base_url = "https://llm.example.org/v1"
api_key_env = "LLM_API_KEY"
timeout = 120
context_length = 262144
```

The selected model host must be permitted by the admin policy. For a
nonlocal OpenAI-compatible model with credentials, the named environment
variable must also be permitted by an appropriate `[[model.credentials]]`
rule. Secrets belong in environment variables, not in static headers.


## Time zones

The current time in the system prompt uses the process's local time zone
unless an IANA time zone is configured:

```toml
[agent]
timezone = "Europe/Berlin"
```

This affects only the time included in the system prompt; it does **not**
change MCP parameters or data timestamps.


## Precedence

User configuration → project overlay → explicit launch options (where supported). Administrative policy constrains the resulting selection rather than participating in this merge. See each reference for type, default and scope.
