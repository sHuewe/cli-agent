# A2A server (experimental)

[A2A](README.md) · [Interfaces](../README.md)

The optional native cli-agent-a2a-server interface exposes one configured
agent to another Agent2Agent client. It implements a deliberately narrow
[A2A 1.0 JSON-RPC](https://a2a-protocol.org/v1.0.1/specification/) profile:
stateless, blocking SendMessage calls, returning a direct Message instead
of a Task. It does not claim complete A2A protocol conformance. No streaming,
push notifications, binary inputs/outputs, task persistence, remote approvals,
or multi-user authorization. The standalone [A2A client](a2a-client.md) is
available separately in the main cli-agent runtime. The existing HTTP stack is reused;
no additional A2A SDK dependency is introduced.

## Installation and example

    pip install "shuewe-cli-agent[a2a]"

For Chroma also install the rag extra. Use an existing cli-agent config.toml
with the desired model and OKF/RAG configuration. Create agent-card.toml:

    [agent]
    name = "AuthManager Knowledge Agent"
    description = "Answers questions about AuthManager architecture and functionality."
    version = "1.0.0"

    [[skills]]
    id = "authmanager-knowledge"
    name = "AuthManager Knowledge"
    description = "Answers questions using the configured AuthManager knowledge."
    tags = ["architecture", "authentication"]
    examples = ["How is authentication implemented?"]

These descriptive A2A skills are not executable cli-agent skills. The server
generates the standard JSON card with actual endpoint, protocol version,
capabilities, text modes and bearer requirements. The card is public at
/.well-known/agent-card.json; do not put confidential data or credentials in it.

Generate a dedicated random bearer token file outside the workspace, e.g.:

    python -c "import secrets; print(secrets.token_hex(32))" > C:/private/a2a-token.txt

Use a TLS certificate and private key issued for the advertised hostname.
Protect the key and token with OS permissions; neither may be within the
workspace. For Windows CMD (replace the example paths and hostname):

    cli-agent-a2a-server ^
      --config authmanager.toml ^
      --card agent-card.toml ^
      --workspace C:/dev/authmanager ^
      --with-os-read ^
      --add-file-context README.md ^
      --approve-tool os__read_file ^
      --host 0.0.0.0 ^
      --port 8443 ^
      --public-url https://authmanager-agent.intern:8443/a2a ^
      --tls-cert C:/private/server.crt ^
      --tls-key C:/private/server.key ^
      --token-file C:/private/a2a-token.txt

By default the server binds to 127.0.0.1, with an HTTPS URL for that address.
Explicit non-loopback binding requires --public-url and TLS. Bearer
authentication is mandatory by default and for all non-loopback deployments. For HTTPS the certificate must be trusted
by the client; TLS 1.2+ is enforced. Exact advertised Host, no forwarded
host/protocol headers, no browser Origin and no browser UI. Firewall
non-loopback bindings to trusted callers; this is not a production
multi-tenant service. The operator is responsible for certificate validity
and distribution, token generation/rotation and access to the listener.

### Local development without TLS

For local development only, explicitly select cleartext HTTP:

    cli-agent-a2a-server --config authmanager.toml --card agent-card.toml --workspace C:/dev/authmanager --allow-insecure-localhost --token-file C:/private/a2a-token.txt

The default endpoint becomes `http://127.0.0.1:8443/a2a`.
No certificate or key is needed (omit both TLS options). The server binds only
to the literal address 127.0.0.1 or ::1 in this mode. If supplied,
`--public-url` must use HTTP and the same literal loopback address and port.
Non-loopback listeners, alternate advertised hosts and forwarded requests
are rejected. Bearer authentication remains enabled unless explicitly disabled.
Keep the token file outside the workspace. Request validation, admin policies and
approval rules are unchanged.
HTTP does not encrypt the token or request; do not expose this listener via a
reverse proxy or tunnel. Use HTTPS for network deployments.

### Local development without authentication

For a dedicated local test agent, explicitly replace `--token-file` with `--no-auth`:

    cli-agent-a2a-server --config authmanager.toml --card agent-card.toml --workspace C:/dev/authmanager --allow-insecure-localhost --no-auth

Only literal 127.0.0.1 or ::1 binding and a matching advertised address are
permitted, with actual loopback peer validation even when TLS is used. The
card omits bearer requirements. Other local processes can invoke the server;
use a dedicated low-privilege workspace and do not forward its port or expose
it via a proxy. All tool approvals and administrative policies still apply.


## Existing execution policy

Every request uses the shared one-shot execution path, with mandatory system
admin policy loaded at startup, a fresh agent and MCP lifecycle, and the same
project config, knowledge, workspace, skills, approval and audit mechanisms.
The process accepts --config, --workspace, --model, --with-os-read,
--with-os-write, --with-data, --with-mcp, --exclude-path, --skill,
--add-web-context, --context-file / --add-file-context and --approve-tool
(repeatable exact names). No interactive approvals; the common preapproval
callback denies all requests not explicitly approved, while ordinary
administrative contract-bound approvals and tools requiring no approval
continue to work. A preapproval is not a permission grant and applies to
all callers and arguments for that tool during the server run.

Requests cannot select paths, workspaces, capabilities, models or credentials.
Local interactive commands (enable/disable/add_web_context/tokens etc.) are
rejected. Only operator-selected web/file context is loaded, using existing
policy checks. The card does not grant capabilities or constrain the prompt.
Use the normal project system prompt to describe the domain and instruct the
agent to cite real OKF/document sources in its answer. The response is plain
text, not a machine-verified evidence graph.

All permitted callers share the configured workspace, tools and knowledge.
A fresh conversation does not roll back filesystem/tool side effects. Enable
write access and broad approvals only if every bearer holder is authorized
for the associated actions. Knowledge outside the workspace, model-provider
transfers, and approved MCP/skill access retain their existing trust model.
Keep all server configuration and credentials outside model-accessible data.
Do not place secrets in the card, file contexts, skills or OKF. Use a
dedicated OS account and isolated workspace for remote deployments.

## Client request

Fetch the card from the advertised origin. Example using httpx:

    import httpx
    import uuid
    from pathlib import Path

    origin = "https://authmanager-agent.intern:8443"
    token = Path("C:/private/a2a-token.txt").read_text().strip()
    import ssl
    tls = ssl.create_default_context(cafile="C:/private/ca.pem")
    with httpx.Client(verify=tls, timeout=620, trust_env=False,
                      follow_redirects=False) as client:
        card = client.get(origin + "/.well-known/agent-card.json").json()
        # Verify the advertised endpoint against your own trusted configuration.
        endpoint = origin + "/a2a"
        assert card["supportedInterfaces"][0]["url"] == endpoint
        response = client.post(endpoint, headers={
            "Authorization": "Bearer " + token, "A2A-Version": "1.0",
        }, json={
            "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
            "params": {"message": {
                "messageId": str(uuid.uuid4()), "role": "ROLE_USER",
                "parts": [{"text": "How does AuthManager handle authentication?"}],
            }},
        })
        response.raise_for_status()
        result = response.json()
        if "error" in result:
            raise RuntimeError(result["error"]["message"])
        print(result["result"]["message"]["parts"][0]["text"])

No conversation or task identifiers are issued. Send the necessary context
again for independent subsequent requests. Existing task IDs are rejected,
ListTasks returns an empty list and unsupported operations return A2A
errors. A2A-Version: 1.0 is required for RPC calls (no 0.3 fallback).
Only application/json, text/plain parts, and blocking responses are supported.
One concurrent execution, 256 KiB-ish request bound (262144 bytes), 64000
UTF-8 prompt bytes, 1 MB answer bound and 600 seconds execution timeout
(configurable with --request-timeout, cleanup may take longer). HTTP
disconnects/timeouts do not guarantee rollback or cancellation of completed
tool effects. No automatic retries or idempotency; avoid blindly retrying
write requests. All failures are sanitized at the wire boundary. The usual
per-agent metadata-only audit is preserved, plus gateway a2a_request
started/success/failed events when enabled. No request text or tokens appear
in gateway audit events. Normal diagnostic logging follows project settings.

Tests: tests/test_a2a_server.py. External SDK interoperability and remote
TLS deployment require deployment-level testing.
