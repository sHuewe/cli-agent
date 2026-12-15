# A2A client (experimental)

The cli-agent can delegate a question to another agent as a native
`a2a__<name>__ask` tool. It consumes an A2A Agent Card and sends a blocking,
stateless A2A 1.0 JSON-RPC `SendMessage`. It is independent of MCP and does not
require installing an A2A SDK. It interoperates with the
[cli-agent A2A server](a2a-server.md) and other peers implementing the same
direct-message, text-only profile. This is **not** full A2A conformance.

## Configure an authorized peer

In machine-wide `admin_config.toml` (Linux: /etc/cli-agent/admin_config.toml;
Windows: C:/ProgramData/cli-agent/admin_config.toml), add the host to the
existing network table and define an exact identity:

```toml
[network]
# Preserve any existing model, MCP and web allowlists.
a2a_allowed_hosts = ["authmanager-agent.intern"]

[[a2a.agents]]
name = "authmanager"
card_url = "https://authmanager-agent.intern:8443/.well-known/agent-card.json"
endpoint_url = "https://authmanager-agent.intern:8443/a2a"
bearer_token_env = "AUTHMANAGER_A2A_TOKEN"
```

Set the dedicated bearer token environment variable in the client process
using your secret-management mechanism. It must match the server's token.
Do not place the value in TOML, prompt, Agent Card, or workspace files.
Use a token specifically scoped to this agent, not a model or MCP credential.
For an internal CA, use the existing host-specific `[[network.tls_trust]]`
configuration with an absolute administrator-controlled CA file.

In your normal user `config.toml`:

```toml
[[a2a_agents]]
name = "authmanager"
card_url = "https://authmanager-agent.intern:8443/.well-known/agent-card.json"
enabled = true
timeout_seconds = 300
```

Multiple entries are supported. Names are unique lowercase identifiers.
Disabled entries are omitted. Workspace `.cli-agent/project.toml` cannot
select A2A agents; selection is made in operator-controlled user config.
A user entry must match an admin identity exactly, and both URLs must be
allowlisted and on the same origin. Credentials are bound to that exact
RPC URL, not sent to card discovery. A peer cannot override the address by
advertising a different interface, through redirect, or through tool input.
TLS certificate and hostname verification (TLS 1.2+) are enforced; proxies
and CA overrides from the environment are not used.

For local development only, use `http://127.0.0.1:8443` (or literal
`http://[::1]:8443`) consistently in both files, add the IP to
`a2a_allowed_hosts`, and set `allow_insecure_localhost = true` on the admin
identity. HTTP is intentionally prohibited otherwise. It does not encrypt
the bearer or the request, so do not expose this listener through a tunnel.

## Use from CLI, API/UI, Flow and SDK

Start the usual cli-agent using that config and ask, for example:

    cli-agent --config config.toml "Ask the AuthManager agent how login sessions are validated."

At startup the client retrieves the public Card and requires text modes
and an exact A2A 1.0 JSON-RPC endpoint. An unavailable or incompatible card
is logged by tool identifier and its tool is not offered for this lifecycle.
Restart to rediscover. The agent sees a bounded, untrusted description and
skills list, not credentials or remote system instructions. The only argument
is `{"message": "a self-contained question"}`.

Each delegation requires the existing explicit approval. The callback
receives the exact tool name and proposed message. In CLI, API or one-shot
noninteractive runs the usual repeatable exact-name preapproval works:

    cli-agent --config config.toml --approve-tool a2a__authmanager__ask "Ask the AuthManager agent how login sessions are validated."

Approval allows sending text to the named peer; only enable/preapprove a
peer whose operator and granted capabilities are trusted for every such
message. A remote agent may independently execute tools or have side effects.
There is no remote interactive approval forwarding. The receiving agent
enforces its own execution policy. Session approvals can be reused as with
other tools. `disable a2a__authmanager__ask` / `enable a2a__authmanager__ask`
change tool availability in an interactive session; UI exact tool toggles
work as well. A disabled or allowlist-excluded tool cannot be dispatched.

Flow agentic steps inherit their config and exact
`tool_policy.allowed_tools`. Include `a2a__authmanager__ask` if restricting
the step's tools. A2A is intentionally available only in the main execution
phase, not preparation/planning, Knowledge retrieval, or local delegated
sub-runs. It uses the normal tool-call budget, approval, events and evidence
source registration. A successful response is represented as untrusted text
with its local source reference, not as verified facts or permission to
execute commands. Only the explicit message is transmitted: no automatic
upload of local files, workspace paths, history, skills, evidence or prompts.

The Python SDK uses the same file-based configuration:
```python
from cli_agent.sdk import AgentBuilder

async def approve(name, arguments):
    return name == "a2a__authmanager__ask"  # only when that transfer is appropriate

agent = (AgentBuilder()
         .with_admin_config(path="/etc/cli-agent/admin_config.toml")
         .with_project_config(path="config.toml", approval_callback=approve)
         .build())
await agent.start()
try:
    result = await agent.ask("Ask the AuthManager agent how sessions are validated.")
    print(result.answer)
finally:
    await agent.close()
```

Trusted SDK hosts can also supply `A2AAgentConfig` and `TrustedA2AAgent`
objects (from `cli_agent.settings.a2a_config`) through `a2a_agents` overrides,
and the admin `a2a_allowed_hosts` override. The SDK's tool listing reports
the normal approval requirement.

## Limits and failure semantics

- Text only; no streaming, Tasks, stateful contexts, files, push
  notifications, automatic discovery or protocol-version fallback.
- 128 KiB card, 64,000 UTF-8 bytes per question, 2 MiB response envelope,
  1,000,000 UTF-8 bytes decoded answer. Card discovery takes at most 15 s per
  configured peer; each call has an overall configurable 1–1,800 s timeout.
  Redirects and compressed responses are rejected.
- No automatic retries. Timeouts and failures are sanitized; a timeout
  does not guarantee that the server aborted the operation.
- Existing metadata-only security audit records connection, approval,
  dispatch and result outcomes. A2A uses regular model/tool diagnostics
  according to the operator's logging configuration; these may include
  message content if enabled. No bearer values enter model context or
  audit events.
- See `tests/test_a2a_client.py` for direct-message server interoperability
  and negative security tests.
