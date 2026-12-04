# Agent Skills (read-only)

The CLI supports a subset of the [Agent Skills specification](https://agentskills.io/specification).
Skills are separate from workspace MCP tools and do not grant any additional
workspace permissions. No shell, Python runtime, dependency installation,
binary resource loading or script execution is provided.

Enable skills in the global user configuration (not workspace project.toml):

    [skills]
    enabled = true
    paths = ["~/.cli-agent/skills", "/opt/company/skills"]

If paths is omitted, the application state directory's skills subdirectory
is used. Roots must be absolute after expanding ~, disjoint from the workspace,
and must not contain symlink/reparse ancestors. Install only reviewed skills
in trusted, host-managed directories; do not make those directories writable
by untrusted processes or external tools.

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
After activation the complete SKILL.md is injected into the main model context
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

Skills are trusted procedural guidance, not a sandbox or authorization
mechanism. A skill cannot enable additional MCP tools. Review content before
installation: malicious instructions may still attempt prompt injection or
misuse already authorized tools. Script files may be read as UTF-8 reference
data, but cannot be executed through this feature.
