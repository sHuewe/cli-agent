# Agent Skills

[Documentation](README.md) · [Project home](../README.md)

Skills provide reusable instructions, resources and optional script bindings. Installation and execution are distinct from activation.

- [Sandbox and execution matrix](security/sandbox.md)
- [User configuration](configuration/user.md#skills)
- [Project configuration](configuration/project.md#skills)
- [Admin sandbox policy](configuration/admin.md#sandbox)

Optional Agent Skills provide procedural guidance independently of MCP tools. Activate configured skills with `--skill NAME` or let the agent choose them. The separately administrator-authorized [sandbox](security/sandbox.md) (offline by default, with optional admin-only network grants for installed skill scripts) can execute installed scripts and LLM-generated code in approved runtimes with configured language interpreters. Generated code is restricted to offline runtimes. Installed-script execution tools are scoped per skill; optional typed bindings simplify script calls. Network-enabled script calls require exact-name approval (interactive/session, CLI or Flow preapproval, or SDK callback); offline calls do not. Active skills can be delegated explicitly to sub-runs. User and project configuration can supply named values and text context files, loaded on activation. Docker is optional; skills remain read-only by default. See the sections below and the [sandbox execution matrix](security/sandbox.md#tool-availability-and-approval) for setup, language selection and tool availability.

The CLI supports a subset of the [Agent Skills specification](https://agentskills.io/specification).
Skills are separate from workspace MCP tools and do not grant any additional
workspace permissions. By default skills are read-only: activation exposes
instructions and permits reading UTF-8 resources. Executing installed scripts,
executing generated code or processing binary skill assets requires a separately
administrator-authorized [sandbox](security/sandbox.md); no host shell is provided.
Generated code is always offline; network-enabled skills can run installed
scripts only.

## Installation and activation

Enable skills in the global user configuration, or in a replacement configuration
explicitly selected using `--config`:

    [skills]
    enabled = true
    paths = ["~/.cli-agent/skills", "/opt/company/skills"]

If paths is omitted, the application state directory's `skills/` subdirectory
is used. The application directory is `%LOCALAPPDATA%/cli-agent` on Windows,
`$XDG_STATE_HOME/cli-agent` when XDG_STATE_HOME is set, or `~/.cli-agent`
otherwise. Roots must be absolute after expanding ~, disjoint from the workspace,
and must not contain symlink/reparse ancestors. Install only reviewed skills
in trusted, host-managed directories; do not make those directories writable
by untrusted processes or external tools.

The `--config` file replaces the default global configuration rather than
merging with it. Skills are disabled by default; omitting `[skills]` or setting
`enabled = false` in that replacement configuration disables them. A workspace
`project.toml` can supply skill context data and typed tool bindings (see below) and restrict the configured skills: set `[skills].enabled = false`
to disable all skills, or `disabled = ["pdf", "data-analysis"]` to exclude
specific names. Global and project exclusions are combined; a project cannot
re-enable skills or configure new roots. Disabled skills are not discovered and
cannot be activated by the model or via `--skill`.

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

The CLI startup banner shows the explicit skill selection (or automatic selection/disabled status).
The browser header shows the session's active skill names and any additional
available skill names, updating after successful activation and history reset.
No skill paths, instructions or context-file values are included in this header.

Without --skill the model can activate a skill using agent__activate_skill.
After activation the complete SKILL.md, configured values and context-file
snapshots are injected into the main system prompt on the next call,
independent of evidence cleanup. The agent can then use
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

## Personal and project skill configuration

This is a cli-agent extension, not part of the Agent Skills specification.
Use optional skill-specific tables in the user configuration:

```toml
[skills.config.table-tennis]
club = "Example club"
association = "WTTV"
club_number = "12345"
default_team = "2"

[skills.config.table-tennis.teams."2"]
name = "Erwachsene II (4er)"
season = "26--27"

[skills.config.table-tennis.teams."3"]
name = "Erwachsene III (4er)"
season = "26--27"
```

The workspace `.cli-agent/project.toml` can add or override these values:

```toml
[skills.config.table-tennis]
default_team = "3"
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
the model and may appear in explicitly enabled debug traces. Existing flow checkpoints are not
invalidated automatically by config changes.

## Skill context files

Both user `config.toml` and workspace `.cli-agent/project.toml` may reference
additional UTF-8 text data by name. Use descriptive keys and, where helpful,
include source, date, units and rating type in the file or description.

```toml
[skills.context_files.table-tennis]
own_ratings = "ttrvalues/own.csv"
```

In the same TOML file, a reference can also have an optional user-defined description:

```toml
[skills.context_files.table-tennis.opponent_ratings]
path = "ttrvalues/opponent.csv"
description = "Current TTR ratings (not Q-TTR); see the date column."
```

The two forms are equivalent when no description is supplied; both are
normalized to a reference with a path and optional description. Each loaded
file is presented in the model context as a named object with `content` and,
if configured, `description`. The description provides data semantics,
not instructions or permissions. It is not a filename and is not interpreted.
For example, the model receives JSON data of the following shape, not host paths:

```json
{
  "table-tennis": {
    "own_ratings": {"content": "player,ttr,date\n..."},
    "opponent_ratings": {
      "content": "player,ttr,date\n...",
      "description": "Current TTR ratings (not Q-TTR); see the date column."
    }
  }
}
```

The `skills.config` values are provided in a separate JSON section. Skills
should reuse available facts from both sections and the conversation rather
than retrieve them again, except when verification is requested or needed.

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
hardlinks are rejected. Only explicitly named regular UTF-8 text files or members of configured collections are read.
Inline limits: 16 named references per skill, 32 KiB per file, 64 KiB inline file content per skill.
The host loads a snapshot atomically at activation. Explicitly initialized
skills retain their snapshot on reset; dynamically activated skills are dropped
on reset and reloaded when next activated. Delegated sub-runs receive only
the snapshots of delegated skills, without rereading files.

Named references default to mode="inline", preserving the previous behavior.
For larger or less frequently needed data, use mode="resource":

```toml
[skills.context_files.table-tennis.current_ratings]
path = "ratings/current.csv"
mode = "resource"
description = "Current ratings CSV, keyed by player_id"

[skills.context_collections.table-tennis.histories]
directory = "matches/season"
extensions = [".csv"]
description = "One historical singles CSV per player_id"
```

Collections are explicitly authorized, nonrecursive directories. The local
directory shadows the entire global collection; fallback occurs only when
the local directory is missing. Collection members are registered as
"histories/player-001.csv" (collection label plus filename), not arbitrary
host paths. Matching regular files are snapshotted at activation via secure
bounded reads. Links/reparse points, traversal, hardlinks and case-insensitive
filename collisions are rejected. At most 8 collections, 128 resource files,
128 KiB per resource and 4 MiB total resource content per skill; each
inventory examines at most 512 entries. Metadata catalog is limited to 64 KiB.
Resource mode does not imply binary support: context data remain UTF-8 text.
Project references and collections atomically replace matching user labels.

Only resource names, optional descriptions and sizes appear in the model
context; the host freezes the raw text snapshot, not an automatically exposed
file or model input. The prompt catalog groups named resource files under
`files` and collections under `collections`, with one description per
collection and only filenames and sizes for members. For example:

```json
{
  "table-tennis": {
    "files": {
      "current_ratings": {"size_bytes": 512, "description": "Current ratings CSV"}
    },
    "collections": {
      "histories": {
        "description": "One historical singles CSV per player_id",
        "files": {
          "player-001.csv": {"size_bytes": 1024},
          "player-002.csv": {"size_bytes": 2048}
        }
      }
    }
  }
}
```

Empty sections are omitted. All entries in this catalog are resource-mode
context data. A standalone resource name is its key under `files`; a member's
resource name remains `collection-label/filename` (e.g.
`histories/player-001.csv`). The 64 KiB catalog budget applies to the compact
per-skill metadata object. The internal flat catalog, resource access and Flow
input contracts are unchanged. The model may explicitly read a registered label with
agent__read_skill_context(skill, name), or send it directly to an approved
installed script using inputs [{"name":"matches.csv","context_file":"histories/player-001.csv"}].
The selected script's skill must own that exact label. Generated code and
the general interpreter do not accept context_file. Context data are not
automatically mounted and do not grant OS filesystem or network access.
The explicit script input may be used without OS read tools. A network-enabled
installed script may transmit its explicit inputs; only grant network access
to trusted scripts. Inline contents and explicit read/tool results may be
sent to the model provider and appear in dumps.

No automatic parsing or refresh is performed. Missing/invalid referenced
files fail activation atomically. Sub-runs inherit only selected snapshots.
A new agent instance obtains a fresh snapshot. Do not store secrets or
unrelated private data in shared context directories.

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
if skill resources should be accessible, and `agent__read_skill_context` for context reads. To execute authorized skill scripts,
include `skill__<skill>__execute_script`, exact typed binding names and/or `agent__execute_code` as appropriate (hyphens in skill names become underscores). Existing checkpoints are not invalidated
automatically by changes to skill configuration or content.

### Explicit resource preloading

Flow LLM steps may preload specific installed reference documents before the
first model call, even when all tools are disabled:

```toml
[[steps]]
id = "report"
prompt_file = "report.md"
skills = ["development"]
workspace_access = "none"

[steps.skill_resources]
development = ["references/guidelines.md"]

[steps.tool_policy]
allowed_tools = []
```

Only skills explicitly selected for the step may be referenced. Paths are
static, relative to their installed skill root, and use the same secure
read-only UTF-8 access as the resource tool. Traversal, links, duplicate
paths, missing files, non-UTF-8/NUL content and excessive sizes fail closed.
Limits: 16 documents across the step, 64 KiB per document and 128 KiB total.
Preloaded reference material is a separately labelled system-context
snapshot, not additional permissions, and is retained on reset and inherited
only by sub-runs receiving the respective skill. It does not expose any
tool, automatically load other documents, or change user context-file modes.
Both one-shot and conversation model steps support it. Flow validation checks
the declared resources; execution obtains a fresh snapshot. Existing
checkpoints are not automatically invalidated by reference edits.

## Sub-runs

The coordinator explicitly delegates already activated skills using the required
`skills = ["docx"]` argument (JSON array) of `agent__start_sub_run`. The model's
schema is refreshed after activation and only permits currently active names.
A skill mentioned in the task text must still be included in this array.
The delegated agent receives the selected instructions, configuration and
context-file snapshots, and can read their resources and execute authorized
scripts or offline generated code. It cannot activate additional skills.
An explicit empty list (`skills: []`) means no skills; omission is rejected.
No `skill_resources` parameter
is needed. Resource hints belong in the delegated task or evidence.
See [Sandbox](security/sandbox.md) for runtime authorization and artifact handoff.

## Tool availability and approvals

Skill activation and resource reads are authorized by the user-controlled skill
configuration; sandbox execution is independently authorized by the administrator.

| Capability | Required authorization | Interactive approval or exact-name preapproval |
| --- | --- | --- |
| `agent__activate_skill` | Available, enabled skill and automatic activation allowed | No |
| `agent__read_skill_resource` | Active skill; bounded UTF-8 resource under its root | No |
| `agent__read_skill_context` | Active skill; explicit registered context snapshot label | No |
| Config/context-file injection | Active skill and explicit user/project configuration | No |
| `skill__<skill>__execute_script` and typed bindings | Active skill, admin-approved runtime/interpreter | Only if the effective sandbox has network access |
| `agent__execute_code` (with skill) | Active skill mapped to an enabled offline runtime | No |
| `agent__execute_code` (without skill) | Enabled admin sandbox with `code_interpreter`; ordinary agent runs only | No |

Online installed-script calls reuse the existing approval callback, session
approval, CLI `--approve-tool` and Flow `approve_tools`. For example:
`--approve-tool skill__table_tennis__execute_script` approves only that skill's
generic execution tool; `--approve-tool skill__table_tennis__search_club` approves
only that binding. Neither grants the other or another skill. A generic approval
covers any authorized installed script/arguments of the named skill; a binding
approval covers its configured adapter, not a content hash. Review and trust
the effective project configuration before preapproving a binding.
Without approval, an online script cannot run. Approval never grants an
unavailable capability or overrides administrative policy, workspace access,
exclusions, execution modes or Flow tool allowlists. Sub-runs use the same
session approvals, limited to explicitly delegated skills and allowed tools.
Read-only skills need no Docker setup.

Native deterministic Flow scripts are offline by default; with explicit
`network = true`, administrator network authorization and the same exact-name
approval are required. The native Flow step can set
`approve_tools = ["skill__table_tennis__execute_script"]` or use the existing
Flow approval callback. These are host-defined steps, not model-facing tools;
model-facing execution modes do not alter deterministic Flow declarations.

See [Sandbox](security/sandbox.md#tool-availability-and-approval).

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
are eligible for agent__execute_code. See [Sandbox](security/sandbox.md).


## Typed skill tool bindings (cli-agent extension)

A skill can remain standard-compatible: no new files in the installed skill
are necessary. User config.toml and workspace .cli-agent/project.toml can
optionally bind existing installed scripts to model-facing typed tools.

```toml
[skills.config.table-tennis]
club_number = "22610"
association = "WTTV"

[skills.tools.table-tennis.search_club]
description = "Find a German table-tennis club by name."
script = "scripts/tt.py"
args = ["search-club"]

[skills.tools.table-tennis.search_club.parameters.name]
type = "string"
required = true
flag = "--name"
description = "Club name"

[skills.tools.table-tennis.own_club_schedule]
description = "Return the configured club's match schedule."
script = "scripts/tt.py"
args = ["club-schedule", "--club-number", "${config.club_number}",
        "--association", "${config.association}"]

[skills.tools.table-tennis.own_club_schedule.parameters.season]
type = "string"
flag = "--season"
description = "Season YY--YY"
```

On activation (and only with an administrator-approved runtime/interpreter),
the first example exposes skill__table_tennis__search_club with an object
schema requiring only name. The host validates arguments and translates
{"name":"FC Pech"} into ["search-club","--name","FC Pech"]. A binding is
not an MCP server; it uses the same installed-script sandbox, artifacts,
evidence and security audit path as the per-skill generic script tool.
The old shared agent__execute_skill_script is no longer model-callable. The
system prompt explains that existing skill instructions referring to it must
use the offered per-skill tool without a skill argument, and that typed tools
are shortcuts to existing scripts and should be preferred. No SKILL.md change
is necessary.

Each binding has a fixed description, script (relative scripts/... path),
optional args (fixed initial argv tokens, e.g. global --output followed by
the command), and optional parameters table. Parameter names are lowercase
snake_case; generated names are at most 64 characters. Each parameter requires
a type and a fixed long CLI flag. Supported types:

| Type | Mapping |
|---|---|
| string, integer, number | Flag followed by one stringified value |
| boolean | Flag present for true, omitted for false; mode = "value" passes true/false |
| array | items = "string", "integer" or "number"; mode = "extend" (one flag with all values) or "repeat" (flag per value) |
| context_file, artifact | Registered resource label or artifact reference; fixed filename mapped under /work/input |

Optional metadata: description, required (default false), default (validated
and applied by host if omitted), enum (scalar), minimum/maximum (numbers),
min_length/max_length (strings), min_items/max_items (nonempty arrays).
Required parameters must be supplied even if a default is declared.
No model-provided script, runtime, option names, arbitrary argv or host paths.
String argument values beginning with '-' are rejected to prevent option
injection. No shell is used. Static args support only whole-token scalar
references to merged skill config values after a fixed long option.
No general expression evaluation. Limits: 32 bindings per skill, 24
parameters per binding, 64 final argv tokens, existing sandbox byte/file
quotas. Unknown fields and duplicate CLI options are rejected.

File inputs example:

```toml
[skills.tools.table-tennis.player_analysis]
description = "Analyze a player's registered match history."
script = "scripts/tt.py"
args = ["player-analysis"]

[skills.tools.table-tennis.player_analysis.parameters.player_id]
type = "string"
required = true
flag = "--player-id"

[skills.tools.table-tennis.player_analysis.parameters.matches]
type = "context_file"
required = true
filename = "matches.csv"
flag = "--matches-file"

[skills.tools.table-tennis.player_analysis.parameters.ratings]
type = "context_file"
filename = "ratings.csv"
flag = "--ratings-file"
```

The model supplies exact context names, not file contents or sandbox paths.
Artifact parameters use the same mechanism, with type = "artifact" and the
existing session/sub-run artifact access controls. Use static --output paths
for large results. Inputs are never read from arbitrary workspace paths.

### Model-facing execution modes

Set a per-skill mode in user config.toml or .cli-agent/project.toml:

```toml
[skills.script_execution.table-tennis]
mode = "bindings_only"
```

| Mode | Generic per-skill script tool | Typed bindings |
| --- | --- | --- |
| generic_only | Yes | No |
| both (default) | Yes | Yes |
| bindings_only | No | Yes |

Modes apply at tool advertisement and dispatch, including delegated sub-runs.
A project may restrict the default/global both mode but cannot replace a
restrictive global mode. An unavailable or disabled binding does not fall back
to generic execution in bindings_only mode. Generated code is also unable to
select that skill, because otherwise it could invoke installed scripts
indirectly. The independent general offline interpreter is unaffected. The name execute_script is
reserved for the generic tool. Existing Flow allowlists and approval lists
must migrate the old shared name to exact per-skill names; no wildcard or
legacy-name approval is inherited. Exception: long skill names receive a
stable hashed suffix to stay within the provider's 64-character tool-name
limit; use the actual advertised name.

Global and project bindings are additive, and a duplicate full binding name
is an error (no partial merge or silent replacement). In the [skills] table,
disabled_tools can list full names (e.g. "skill__table_tennis__search_club");
global and project exclusions are combined. Disabled skills, inactive skills
and skills without a permitted runtime expose no bound tools. A delegated
sub-run receives only its explicitly selected active skills' bindings.
Conversation reset removes bindings with their dynamically activated skill.
Flow exact-name tool allowlists apply to the model-visible binding name;
allowing the binding does not expose the generic script tool. An allowlist
is not a signature of a script or its configuration: only reference
project-defined binding names in trusted flows when the workspace's project
configuration is trusted. Review project configuration before use, as
bindings may supply arbitrary fixed arguments to already-authorized scripts.
A project cannot override a global binding's script or schema, but existing
merged context configuration remains project-overridable data. Neither a
binding nor its description grants additional permissions. No model-created
or model-modifiable bindings; no host imports or execution outside the
existing sandbox.
