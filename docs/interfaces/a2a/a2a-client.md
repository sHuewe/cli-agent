# A2A client (experimental)

[A2A](README.md) · [Interfaces](../README.md)

The cli-agent can delegate a question to another agent as a native
`a2a__<name>__ask` tool. It consumes an A2A Agent Card and sends a blocking,
single-turn A2A 1.0 JSON-RPC `SendMessage`. It accepts a direct Message or a
Task containing text artifacts. For a pending Task, it polls `GetTask`
until completion or the configured timeout. It is independent of MCP
and does not require installing an A2A SDK. It interoperates with the
[cli-agent A2A server](a2a-server.md) and other peers implementing this
text-only profile. This is **not** full A2A conformance.

## Configure an authorized peer

In machine-wide `admin_config.toml` (Linux: /etc/cli-agent/admin_config.toml;
Windows: C:/ProgramData/cli-agent/admin_config.toml), extend the existing
network table. No individual registration is required for discovery.

```toml
[network]
a2a_allowed_hosts = ["127.0.0.1", "::1", "authmanager-agent.intern"]
```

Select agents in user `config.toml` or workspace `.cli-agent/project.toml`:

```toml
[[a2a_agents]]
name = "authmanager"
card_url = "http://127.0.0.1:8443/.well-known/agent-card.json"
enabled = true
timeout_seconds = 300
```

Multiple entries are supported. Names are unique lowercase identifiers.
Disabled entries are omitted. As with other config arrays, a project-level
A2A list replaces the inherited list. The client discovers a compatible
A2A 1.0 JSON-RPC endpoint on the same origin as the card. Both URLs must
pass the admin host allowlist. HTTPS is required except for literal
127.0.0.1 or ::1 HTTP. TLS certificate and hostname verification (TLS 1.2+)
are enforced; proxies and CA overrides from the environment are not used.
Redirects are rejected. For an internal CA use host-specific
`[[network.tls_trust]]` with an administrator-controlled absolute CA path.

### Optional bearer authentication

For a peer requiring a token, add the following **only** to admin config:

```toml
[[a2a.credentials]]
name = "authmanager"
url = "http://127.0.0.1:8443/a2a"

[a2a.credentials.from_env.authentication]
bearer = "AUTHMANAGER_A2A_TOKEN"
```

The URL is a credential binding, not a second discovery setting. The token
is sent only to the exact discovered RPC URL with the matching agent name,
never to the card. If there is no matching binding the request has no
Authorization header. A configured matching credential must be present
and valid; there is no silent fallback to anonymous access. A peer may
reject anonymous requests. Supply the dedicated token through the client
process environment, never as a literal in TOML, prompt, or Agent Card.
The user/project config is identical for authenticated and anonymous peers.
Local HTTP does not encrypt data or tokens; never expose a local listener
through a tunnel. For the own server, see explicit local `--no-auth` mode.

## Use from CLI, API/UI, Flow and SDK

Start the usual cli-agent using that config and ask, for example:

    cli-agent --config config.toml "Ask the AuthManager agent how login sessions are validated."

At startup the client retrieves the public Card and requires text modes
and a policy-authorized A2A 1.0 JSON-RPC endpoint. An unavailable or incompatible card
is logged by tool identifier and its tool is not offered for this lifecycle.
Restart to rediscover. The agent sees a bounded, untrusted description and
skills list, not credentials or remote system instructions. The only argument
is `{"message": "a self-contained question"}`.

When at least one A2A tool is available, the runtime adds a generic
coordination rule to its system prompt: infer capabilities and information
requirements from tool descriptions, resolve dependencies, and use intermediate
results as input to subsequent delegations when needed. No domain-specific
orchestrator prompt or fixed delegation sequence is required by the runtime.
The model still decides how to coordinate the agents; the existing approval
and untrusted-data rules remain in force.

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

Trusted SDK hosts can also supply `A2AAgentConfig` and `A2ACredential`
objects (from `cli_agent.settings.a2a_config`) through the project `a2a_agents` and admin `a2a_credentials` overrides,
respectively, together with the admin `a2a_allowed_hosts` override. The SDK's tool listing reports
the normal approval requirement.

## Limits and failure semantics

- Text only. A completed Task is read from its text artifacts in response
  order; submitted and working Tasks are polled every second at the same
  authorized endpoint, with the same credential binding and fresh RPC
  identifiers. Failed, rejected, canceled, input-required, auth-required,
  unknown states and malformed responses fail closed.
- The configured timeout includes initial submission, all status requests
  and waits. No Task IDs or contexts are retained between tool calls.
  No streaming, task cancellation, continuation, files, push notifications,
  automatic discovery or protocol-version fallback. The cli-agent **server**
  still returns independent direct Messages.
- 128 KiB card, 64,000 UTF-8 bytes per question, 2 MiB response envelope,
  1,000,000 UTF-8 bytes decoded answer. Card discovery takes at most 15 s per
  configured peer; each call has an overall configurable 1–1,800 s timeout.
  Redirects and compressed responses are rejected.
- No automatic retries of failed requests or resubmission of SendMessage.
  Polling is a read of an existing task, not a resubmission. Timeouts and failures are sanitized; a timeout
  does not guarantee that the server aborted the operation.
- Existing metadata-only security audit records connection, approval,
  dispatch and result outcomes. A2A uses regular model/tool diagnostics
  according to the operator's logging configuration; these may include
  message content if enabled. No bearer values enter model context or
  audit events.
- See `tests/test_a2a_client.py` for direct-message server interoperability
  and negative security tests.
