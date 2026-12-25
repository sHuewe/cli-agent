# Agent Skills and execution

[Documentation](../README.md) · [Project home](../../README.md)

Skills provide reusable instructions, resources and optional script bindings. Installation and execution are distinct from activation.

- [Complete skills reference](../skills.md)
- [Sandbox and execution matrix](../sandbox.md)
- [User configuration](../configuration/user.md#skills)
- [Project configuration](../configuration/project.md#skills)
- [Admin sandbox policy](../configuration/admin.md#sandbox)

## Agent Skills

Optional [Agent Skills](../skills.md) provide procedural guidance independently of MCP tools. Activate configured skills with `--skill NAME` or let the agent choose them. The separately administrator-authorized [sandbox](../sandbox.md) (offline by default, with optional admin-only network grants for installed skill scripts) can execute installed scripts and LLM-generated code in approved runtimes with configured language interpreters. Generated code is restricted to offline runtimes. Installed-script execution tools are scoped per skill; optional typed bindings simplify script calls. Network-enabled script calls require exact-name approval (interactive/session, CLI or Flow preapproval, or SDK callback); offline calls do not. Active skills can be delegated explicitly to sub-runs. User and project configuration can supply named values and text context files, loaded on activation. Docker is optional; skills remain read-only by default. See [Skill configuration and approvals](../skills.md) and the [sandbox execution matrix](../sandbox.md#tool-availability-and-approval) for setup, language selection and tool availability.

## AI output labeling

Optional `[output].ai_label`, CLI `--ai-label`, and Flow step `ai_label` mark explicit model output files with model/provider provenance. `sidecar` preserves output bytes; `inline` additionally marks human-readable MD/TXT. See [AI output labeling](../output-labels.md) for admin minimums and limits.

## Experimental A2A server

Expose a configured cli-agent as a stateless, authenticated A2A 1.0 text agent with `shuewe-cli-agent[a2a]`. See [A2A server](../a2a-server.md) for the operator configuration, TLS, approval semantics and client example.

Delegate text questions to explicitly configured peers through native `a2a__<name>__ask` tools. See [A2A client](../a2a-client.md) for admin policy, user config, approval and protocol limits.

