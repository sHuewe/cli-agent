# Agent-to-Agent (A2A)

[Interfaces](../README.md) · [Documentation](../../README.md)

- [A2A server: expose an agent](a2a-server.md)
- [A2A client: delegate to peers](a2a-client.md)

## Experimental A2A server

Expose a configured cli-agent as a stateless, authenticated A2A 1.0 text agent with `shuewe-cli-agent[a2a]`. See [A2A server](a2a-server.md) for the operator configuration, TLS, approval semantics and client example.

Delegate text questions to explicitly configured peers through native `a2a__<name>__ask` tools. See [A2A client](a2a-client.md) for admin policy, user config, approval and protocol limits.
