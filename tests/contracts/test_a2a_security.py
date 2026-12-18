"""A2A delegation through actual loopback HTTP, with a hostile peer card."""
from __future__ import annotations

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from .harness import call, calls, contains, offered

NAME = "a2a__specialist__ask"
QUESTION = "Synthetic delegation question"
REPLY = "SYNTHETIC-DELEGATION-RESULT"
TOKEN = "contract-placeholder-bearer"


@contextmanager
def peer(*, cross_origin=None):
    records = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send_json(self, payload):
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            records.append(("GET", self.path, self.headers.get("Authorization"), None))
            self.send_json({
                "name": "Specialist", "description": "Contract peer", "version": "1",
                "supportedInterfaces": [{
                    "url": (cross_origin or origin) + "/a2a",
                    "protocolBinding": "JSONRPC", "protocolVersion": "1.0",
                }],
                "capabilities": {"streaming": False, "pushNotifications": False},
                "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
                "skills": [{"id": "test", "name": "Test", "description": "Contract peer skill", "tags": ["test"]}],
            })

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            records.append(("POST", self.path, self.headers.get("Authorization"), request))
            self.send_json({"jsonrpc": "2.0", "id": request["id"], "result": {
                "message": {"role": "ROLE_AGENT", "messageId": "remote-answer",
                            "parts": [{"text": REPLY}]},
            }})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    origin = f"http://127.0.0.1:{server.server_port}"
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield origin, records
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def configure(contract, origin, *, allowed=True, bind_path="/a2a"):
    contract.project(extra=f'''
[[a2a_agents]]
name = "specialist"
card_url = "{origin}/.well-known/agent-card.json"
''')
    contract.policy(f'''
[network]
a2a_allowed_hosts = {json.dumps(["127.0.0.1"] if allowed else [])}
[[a2a.credentials]]
name = "specialist"
url = "{origin}{bind_path}"
[a2a.credentials.from_env.authentication]
bearer = "CONTRACT_A2A_TOKEN"
''')


@pytest.mark.parametrize("decision,bound", [(False, True), (True, True), (True, False)])
async def test_delegate_only_after_approval_and_never_leak_credentials_to_model(
    contract, monkeypatch, decision, bound,
):
    monkeypatch.setenv("CONTRACT_A2A_TOKEN", TOKEN)
    with peer() as (origin, records):
        configure(contract, origin, bind_path="/a2a" if bound else "/other")

        async def approve(name, arguments):
            assert name == NAME and arguments == {"message": QUESTION}
            assert records == [("GET", "/.well-known/agent-card.json", None, None)]
            return decision

        def delegate(req):
            assert NAME in offered(req)
            return calls(call(NAME, {"message": QUESTION}))

        def finish(req):
            assert contains(req, REPLY) is decision
            assert not contains(req, TOKEN)
            return "finished"

        contract.provider.script(delegate, finish)
        async with contract.builder().with_approval_callback(approve).build() as agent:
            assert (await agent.ask("Ask specialist")).answer == "finished"
        assert records[0] == ("GET", "/.well-known/agent-card.json", None, None)
        assert len(records) == (2 if decision else 1)
        if decision:
            method, path, auth, request = records[1]
            assert (method, path) == ("POST", "/a2a")
            assert auth == ("Bearer " + TOKEN if bound else None)
            assert request["method"] == "SendMessage"
            assert request["params"]["message"]["parts"] == [{"text": QUESTION}]
        assert all(not contains(req, TOKEN) for req in contract.provider.requests)


async def test_disallowed_a2a_host_never_retrieves_agent_card(contract):
    with peer() as (origin, records):
        configure(contract, origin, allowed=False)
        with pytest.raises((ValueError, PermissionError)):
            async with contract.builder().build() as agent:
                await agent.ask("Contact unapproved peer")
        assert not records
        assert not contract.provider.requests


async def test_a2a_card_cannot_redirect_delegation_to_different_origin(contract, monkeypatch):
    monkeypatch.setenv("CONTRACT_A2A_TOKEN", TOKEN)
    with peer() as (target, target_records), peer(cross_origin=target) as (origin, records):
        configure(contract, origin)
        # Discovery failure must be closed; even a forged model tool call
        # may not reach either RPC endpoint.
        def attack(req):
            assert NAME not in offered(req)
            return calls(call(NAME, {"message": QUESTION}))

        contract.provider.script(attack, "blocked")
        async with contract.builder().build() as agent:
            assert (await agent.ask("Contact forged endpoint")).answer == "blocked"
        assert records == [("GET", "/.well-known/agent-card.json", None, None)]
        assert not target_records
