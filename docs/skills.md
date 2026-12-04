# Agent Skills (read-only)

The CLI supports a subset of the [Agent Skills specification](https://agentskills.io/specification).
Skills are separate from workspace MCP tools and do not grant any additional
workspace permissions. No shell, Python runtime, dependency installation,
binary resource loading or script execution is provided.

Enable skills in the global user configuration, or in a replacement configuration
explicitly selected using `--config` (not workspace `project.toml`):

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
`enabled = false` in that replacement configuration disables them. Any `[skills]`
table in workspace `project.toml` is currently rejected, including a disable-only
setting. There is no separate per-project skill filter yet.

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
CLI-launched Web UI sessions. Skill tools and instructions are not delegated
to knowledge phases or sub-runs. Dynamic activations are not serialized into
persistent API sessions. Flow steps retain their tool allowlists; no special
Flow activation syntax is introduced.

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
remain tool results, not additional system messages. Future script outputs and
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
reference data, but cannot be executed through this feature. Any future script
execution capability requires a separate administrative authorization model.
