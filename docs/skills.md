# Agent Skills

The CLI supports a subset of the [Agent Skills specification](https://agentskills.io/specification).
Skills are separate from workspace MCP tools and do not grant any additional
workspace permissions. By default skills are read-only. Installed scripts and generated code
and binary assets can be processed only through the separately administrator-authorized
[sandbox](sandbox.md) (offline by default); no host shell is provided.

Enable skills in the global user configuration, or in a replacement configuration
explicitly selected using `--config`:

    [skills]
    enabled = true
    paths = ["~/.cli-agent/skills", "/opt/company/skills"]

If paths is omitted, the application state directory's skills subdirectory
is used. Roots must be absolute after expanding ~, disjoint from the workspace,
and must not contain symlink/reparse ancestors. Install only reviewed skills
in trusted, host-managed directories; do not make those directories writable
by untrusted processes or external tools.

The `--config` file replaces the default global configuration rather than
merging with it. Skills are disabled by default; omitting `[skills]` or setting
`enabled = false` in that replacement configuration disables them. A workspace
`project.toml` can supply skill context data (see below) and restrict the configured skills: set `[skills].enabled = false`
to disable all skills, or `disabled = ["pdf", "data-analysis"]` to exclude
specific names. Global and project exclusions are combined; a project cannot
re-enable skills or configure new roots. Disabled skills are not discovered and
cannot be activated by the model or via `--skill`.

### Personal and project skill configuration

This is a cli-agent extension, not part of the Agent Skills specification.
Use optional skill-specific tables in the user configuration:

```toml
[skills.config.table-tennis]
club = "Example club"
association = "WTTV"
club_number = "12345"
default_team = 2
teams = [2, 3]
```

The workspace `.cli-agent/project.toml` can add or override these values:

```toml
[skills.config.table-tennis]
default_team = 3
```

Tables merge recursively; scalar values and arrays are replaced by project
values. Configuring a name never enables a skill, changes discovery, grants
tools, selects a sandbox or expands permissions. Configuration for unavailable
or inactive skills is not included in the model context. Once a skill is
activated its configuration appears alongside its instructions, as JSON data,
not additional instructions. Explicit user facts override configured defaults;
reuse existing information unless verification is needed. Flow steps and
sub-runs receive only configuration for their selected/delegated active skills.

Values must be TOML tables with valid skill names and JSON-compatible values
(TOML date/time values become ISO strings). Limits: 8 KiB per skill, 64 KiB
total, 16 nested levels. No schema or extra tool is needed. Values are not
automatically passed to scripts or sandbox files; the agent selects explicit
arguments as needed. Do not put credentials or secrets here: data is sent to
the model and may appear in context dumps. Existing flow checkpoints are not
invalidated automatically by config changes.

### Skill context files

Both user `config.toml` and workspace `.cli-agent/project.toml` may reference
additional UTF-8 text data by name:

```toml
[skills.context_files.table-tennis]
fritzdorf_ratings = "ttrvalues/fritzdorf.csv"
pech_ratings = "ttrvalues/pech.csv"
```

A reference can also have an optional user-defined description:

```toml
[skills.context_files.table-tennis.fritzdorf_ratings]
path = "ttrvalues/fritzdorf.csv"
description = "Current TTR ratings (not Q-TTR); see the date column."
```

The two forms are equivalent when no description is supplied; both are
normalized to a reference with a path and optional description. Each loaded
file is presented in the model context as a named object with `content` and,
if configured, `description`. The description provides data semantics,
not instructions or permissions. It is not a filename and is not interpreted.

Project values replace the entire matching user file reference (including
its description), regardless of whether short or expanded syntax is used;
other labels are inherited. To prevent stale metadata, replacing a path
does not inherit the previous description. Descriptions must be nonempty
UTF-8 text of at most 2 KiB, and count toward the existing 64 KiB total
reference metadata limit.

For every reference, regardless of its configuration source, the lookup order is:

1. `<workspace>/.cli-agent/context/<filename>`
2. `<application_directory>/context/<filename>` (Windows:
   `%LOCALAPPDATA%/cli-agent/context`; otherwise the existing platform-specific
   application state directory).

Only a missing file triggers fallback; invalid, unreadable or oversized local
files fail activation instead. Both locations are restricted to their dedicated
context directory. Filenames are relative and slash-separated, with subfolders
allowed; absolute paths, traversal, wildcards, symlinks/reparse points and
hardlinks are rejected. Only explicitly named regular UTF-8 text files are read.
Limits: 16 references per skill, 32 KiB per file, 64 KiB file content per skill.
The host loads a snapshot atomically at activation. Explicitly initialized
skills retain their snapshot on reset; dynamically activated skills are dropped
on reset and reloaded when next activated. Delegated sub-runs receive only
the snapshots of delegated skills, without rereading files.

No tool or sandbox filesystem access is granted. File contents are included as
data alongside active skill instructions; they may be sent to the model provider
and included in context dumps. The global context directory is an opt-in pool
of data accessible to projects through this configuration. Do not store secrets
or files there that should not be disclosed to a model for another project.
There is no automatic parsing, refresh or recursive file loading.

Each immediate subdirectory contains a UTF-8 SKILL.md with YAML front matter
(name matching the directory and description). Duplicate names fail startup.
Invalid skills are skipped with a warning. Discovery exposes only names and
descriptions. Example layout:

    skills/
      development/
        SKILL.md
        references/
          guidelines.md

Example SKILL.md:

    ---
    name: development
    description: Review and develop software.
    ---
    Read references/guidelines.md before reviewing code.

Explicit activation (repeat --skill for multiple skills):

    cli-agent --skill development "Review these changes"

Without --skill the model can activate a skill using agent__activate_skill.
After activation the complete SKILL.md is injected into the main system prompt
on the next call, independent of evidence cleanup. The agent can then use
agent__read_skill_resource(skill, path) to read UTF-8 resources relative to
the active skill. No absolute host paths are needed in tool parameters.
Resource paths must use forward slashes. Secure bounded reads reject symlinks,
hardlinks, nonregular files and traversal. The catalog limit is 100; at most
8 skills are active; SKILL.md is limited to 32 KiB and each resource to 64 KiB.

Skills stay active for the lifetime of the agent instance. Resetting the
conversation removes model-activated skills and retains explicitly selected
skills. This initial implementation supports CLI one-shot, interactive and
CLI-launched Web UI and standalone API sessions. Skill tools and instructions are never delegated to knowledge phases. Sub-runs
receive only already active skills explicitly listed by the coordinator. Dynamic activations are not serialized into
persistent API sessions.

## Flow steps

In a flow, skills must be explicitly selected per LLM step:

```toml
[[steps]]
id = "review"
prompt_file = "review.md"
skills = ["development", "review"]

[[steps]]
id = "summarize"
prompt_file = "summary.md"
```

Only the selected skills are discovered and activated before the first model
call. Without `skills` (or with `skills = []`), no skill catalog, instructions
or tools are exposed. Automatic activation is disabled for all Flow model
runs; each step, iteration, retry and nested flow uses its own explicit list.
Unknown, disabled or unavailable selected skills fail before the model call.
Selection is supported for one-shot and conversation LLM steps, not for
subflow calls or deterministic steps. A step's tool allowlist still applies:
when using a tool policy, include `agent__read_skill_resource` in `allowed_tools`
if skill resources should be accessible. To execute authorized skill scripts,
include `agent__execute_skill_script` and/or `agent__execute_code` as appropriate. Existing checkpoints are not invalidated
automatically by changes to skill configuration or content.

## Sub-runs

The coordinator may delegate an already activated skill using the optional
`skills = ["docx"]` argument (JSON array) of `agent__start_sub_run`.
The delegated agent receives the selected instructions and can read their
resources and execute authorized code. It cannot activate additional skills.
Omission or an empty list means no skills; no `skill_resources` parameter
is needed. Resource hints belong in the delegated task or evidence.
See [Sandbox](sandbox.md) for runtime authorization and artifact handoff.

## Trust model and security boundary

**Whoever installs a skill and enables it for use explicitly trusts its
instructions.** This is an intentional design decision: configured local skills
are trusted instruction sources, not arbitrary external reference data. Every
skill discoverable in an enabled, explicitly configured root is considered
approved for instruction use; there is no separate per-skill trust flag or
approval prompt. Model-selected activation does not constitute a new trust decision.

The skill catalog (name and description) and the complete activated `SKILL.md`
are placed in the system prompt. Unlike external MCP instructions, they are not
moved into a synthetic user message and do not require a separate
`trust_instructions` flag. Resource contents returned by `agent__read_skill_resource`
remain tool results, not additional system messages. Sandbox script outputs and
retrieved web content must not be elevated to system instructions merely because
an active skill requested them.

The current trust decision is made through the user-controlled global or explicitly
selected configuration, not machine-wide administrator policy. Only reviewed
skills should be installed in trusted, host-managed roots; untrusted users,
processes and external tools must not be able to modify those files. Enabling a
root trusts all eligible skills there, including subsequently added skills and
updates discovered by a later agent instance. The implementation does not verify
signatures or pin content hashes, and path validation is not proof of authenticity.

This is instruction trust, not an authorization mechanism. Skills cannot expand
MCP, network, workspace or Flow permissions or bypass existing approvals.
Malicious or compromised skills can still manipulate the model into misusing
already authorized capabilities. All security boundaries must therefore be
enforced independently of prompt compliance. Script files may be read as UTF-8
reference data. Script execution in a skill runtime is possible only for active
skills with a separately approved runtime mapping in the machine-wide sandbox
policy. A separate admin-only `sandbox.network_enabled_skills` allowlist may
grant bridge networking for installed scripts of named mapped skills. Such
skills are excluded from generated code execution; only offline skill runtimes
are eligible for agent__execute_code. See [Sandbox](sandbox.md).
