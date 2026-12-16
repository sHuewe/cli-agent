"""Client transport, approval boundaries, and real server ASGI interoperability."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest

from cli_agent.interfaces import a2a_server
from cli_agent.interfaces.ag_ui_frontend_tools import normalize_frontend_tools
from cli_agent.runtime import a2a_client
from cli_agent.runtime.agent import CliAgent
from cli_agent.runtime.a2a_client import A2AClient, A2AError, dispatch_a2a
from cli_agent.runtime.planning import _planning_tools
from cli_agent.security.network_policy import NetworkConfig
from cli_agent.settings.a2a_config import A2AAgentConfig, A2ACredential
from cli_agent.settings.admin_config import load_admin_config
from cli_agent.settings.config import load_config
from cli_agent.sdk.tools import available_tools

ORIGIN = "https://agent.example:8443"
IDENTITY = A2ACredential("authmanager", ORIGIN + "/a2a", "AUTH_A2A_TOKEN")
SELECTED = A2AAgentConfig("authmanager", ORIGIN + a2a_server.CARD_PATH)
NETWORK = NetworkConfig(a2a_allowed_hosts=("agent.example",))
TOKEN = "a" * 64
NAME = SELECTED.tool_name
QUESTION = "What is the deployment identifier?"


@pytest.fixture
def card(tmp_path):
    path = tmp_path / "card.toml"
    path.write_text('[agent]\nname = "AuthManager"\ndescription = "Answers architecture questions"\n'
                    '[[skills]]\nid = "architecture"\nname = "Architecture"\n'
                    'description = "Deployment identifiers"\ntags = ["architecture"]\n', encoding="utf-8")
    return a2a_server.load_card(path, IDENTITY.url)


class ScriptedModel:
    model = "test"
    base_url = "test://model"

    def __init__(self):
        self.calls = []

    async def chat(self, messages, tools, *, think=None):
        self.calls.append((list(messages), list(tools)))
        if len(self.calls) == 1:
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": "delegate-1", "function": {"name": NAME, "arguments": {"message": QUESTION}}}]}
        return {"role": "assistant", "content": "The answer is NOVA-417."}


def use_transport(monkeypatch, transport):
    real_client = httpx.AsyncClient
    requests = []

    async def record(request):
        requests.append(request)

    def factory(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        assert kwargs["verify"].check_hostname
        return real_client(**kwargs, transport=transport, event_hooks={"request": [record]})

    monkeypatch.setattr(a2a_client.httpx, "AsyncClient", factory)
    return requests


def make_agent(tmp_path, *, approval=None, allowed=None):
    return CliAgent(tmp_path, ScriptedModel(), (), network=NETWORK,
                    a2a_agents=(SELECTED,), a2a_credentials=(IDENTITY,),
                    approval_callback=approval, tool_allowlist=allowed, sub_runs_enabled=False)


@pytest.mark.asyncio
async def test_two_agent_interoperability_and_evidence(tmp_path, monkeypatch, card):
    # The receiving agent is represented by a deterministic answer callback;
    # all of the actual server's HTTP and JSON-RPC validation runs unchanged.
    answer = AsyncMock(return_value="Deployment identifier NOVA-417.")
    app = a2a_server.create_app(card, TOKEN.encode(), answer)
    requests = use_transport(monkeypatch, httpx.ASGITransport(app=app))
    monkeypatch.setenv(IDENTITY.bearer_token_env, TOKEN)
    approval = AsyncMock(return_value=True)
    agent = make_agent(tmp_path, approval=approval)
    events = AsyncMock()
    agent.event_callback = events
    async with agent:
        assert requests[0].method == "GET"
        assert "Authorization" not in requests[0].headers
        assert NAME not in {t["function"]["name"] for t in _planning_tools(agent)}
        info = next(t for t in available_tools(agent) if t.name == NAME)
        assert info.approval_required and info.server == "a2a"
        assert "Deployment identifiers" in info.description
        assert await agent.ask(QUESTION) == "The answer is NOVA-417."
        results = [m for m in agent.model_client.calls[-1][0] if m.get("role") == "tool"]
        result = json.loads(results[-1]["content"])
        assert result["answer"] == "Deployment identifier NOVA-417."
        assert result["source_ref"].startswith("S")
        assert agent._evidence_state.tool_results["delegate-1"]["tool_name"] == NAME
        assert await agent.ask("disable " + NAME) == "A2A-Tool " + NAME + " deaktiviert."
        assert NAME not in {t["function"]["name"] for t in agent._model_tools()}
        assert (await agent.ask("enable " + NAME)).endswith("aktiviert.")
    approval.assert_awaited_once_with(NAME, {"message": QUESTION})
    answer.assert_awaited_once_with(QUESTION)
    assert len(requests) == 2
    assert str(requests[1].url) == IDENTITY.url
    assert requests[1].headers["Authorization"] == "Bearer " + TOKEN
    assert requests[1].headers["A2A-Version"] == "1.0"
    assert "When delegating tasks to external agents, identify their capabilities and information requirements from their tool descriptions. Resolve dependencies between delegated tasks and use intermediate results as input for subsequent delegations when necessary." in agent.model_client.calls[0][0][0]["content"]
    assert TOKEN not in repr(agent.model_client.calls)
    assert ("tool_started", {"call_id": "delegate-1", "tool": NAME}) in [c.args for c in events.await_args_list]
    assert ("tool_finished", {"call_id": "delegate-1", "tool": NAME, "status": "success"}) in [c.args for c in events.await_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["denied", "disabled", "flow", "sub", "planning", "invalid", "unknown"])
async def test_no_message_without_authorization(tmp_path, monkeypatch, card, reason):
    app = a2a_server.create_app(card, TOKEN.encode(), AsyncMock())
    requests = use_transport(monkeypatch, httpx.ASGITransport(app=app))
    approval = AsyncMock(return_value=reason != "denied")
    agent = make_agent(tmp_path, approval=approval, allowed=() if reason == "flow" else None)
    async with agent:
        if reason == "disabled":
            agent.set_tool_enabled(NAME, enabled=False)
        status, _ = await dispatch_a2a(
            agent, NAME if reason != "unknown" else "a2a__other__ask",
            {"message": QUESTION, **({"endpoint": "https://evil.example/"} if reason == "invalid" else {})},
            "call-1", phase=reason if reason in {"sub", "planning"} else "main",
        )
        assert status != "success"
    assert all(r.method == "GET" for r in requests)
    if reason == "flow":
        assert not requests
    if reason == "denied":
        approval.assert_awaited_once()
    else:
        approval.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["cross-origin", "card-path", "old-version", "redirect", "oversize", "duplicate"])
async def test_untrusted_card_cannot_select_target(monkeypatch, card, mutation):
    if mutation == "cross-origin":
        card["supportedInterfaces"][0]["url"] = "https://evil.example/a2a"
    if mutation == "card-path":
        card["supportedInterfaces"][0]["url"] = SELECTED.card_url
    if mutation == "old-version":
        card["supportedInterfaces"][0]["protocolVersion"] = "0.3"
    raw = json.dumps(card).encode()
    if mutation == "oversize":
        raw += b" " * a2a_client.MAX_CARD_BYTES
    if mutation == "duplicate":
        raw = b'{"name":"a",' + raw[1:]

    async def handler(request):
        if mutation == "redirect":
            return httpx.Response(302, headers={"Location": "https://evil.example/card"})
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=httpx.ByteStream(raw))

    requests = use_transport(monkeypatch, httpx.MockTransport(handler))
    client = A2AClient(SELECTED, IDENTITY, NETWORK)
    with pytest.raises(A2AError):
        await client.discover()
    with pytest.raises(A2AError):
        await client.ask({"message": QUESTION})
    assert len(requests) == 1 and requests[0].method == "GET"


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["redirect", "error", "task", "wrong-id", "binary", "compressed", "huge", "timeout", "missing-token", "reflected-token"])
async def test_remote_errors_are_bounded_and_sanitized(monkeypatch, card, mutation):
    async def handler(request):
        if mutation == "redirect":
            return httpx.Response(307, headers={"Location": "https://evil.example/a2a"})
        if mutation == "timeout":
            await asyncio.sleep(10)
        value = {"jsonrpc": "2.0", "id": json.loads(request.content)["id"], "result": {
            "message": {"role": "ROLE_AGENT", "messageId": "1", "parts": [{"text": "OK"}]}}}
        if mutation == "error":
            value = {"jsonrpc": "2.0", "id": value["id"], "error": {"message": TOKEN}}
        if mutation == "task":
            value["result"] = {"task": {"id": "1"}}
        if mutation == "wrong-id":
            value["id"] = "different"
        if mutation == "reflected-token":
            value["result"]["message"]["parts"] = [{"text": TOKEN}]
        if mutation == "binary":
            value["result"]["message"]["parts"] = [{"raw": "aGVsbG8="}]
        headers = {"content-type": "application/json"}
        if mutation == "compressed":
            headers["content-encoding"] = "gzip"
        raw = json.dumps(value).encode()
        if mutation == "huge":
            raw += b" " * a2a_client.MAX_REPLY_BYTES
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(raw))

    requests = use_transport(monkeypatch, httpx.MockTransport(handler))
    if mutation == "missing-token":
        monkeypatch.delenv(IDENTITY.bearer_token_env, raising=False)
    else:
        monkeypatch.setenv(IDENTITY.bearer_token_env, TOKEN)
    client = A2AClient(replace(SELECTED, timeout_seconds=1), IDENTITY, NETWORK)
    client.description = a2a_client.card_description(card)
    client.endpoint_url = IDENTITY.url
    with pytest.raises(A2AError) as error:
        await client.ask({"message": QUESTION})
    assert TOKEN not in str(error.value)
    assert len(requests) == (0 if mutation == "missing-token" else 1)


def test_user_and_admin_config(tmp_path):
    user = tmp_path / "config.toml"
    user.write_text(f'[[a2a_agents]]\nname="authmanager"\ncard_url="{SELECTED.card_url}"\n', encoding="utf-8")
    admin = tmp_path / "admin_config.toml"
    admin.write_text(f'[network]\na2a_allowed_hosts=["agent.example"]\n[[a2a.credentials]]\nname="authmanager"\n'
                     f'url="{IDENTITY.url}"\n[a2a.credentials.from_env.authentication]\n'
                     f'bearer="{IDENTITY.bearer_token_env}"\n', encoding="utf-8")
    assert load_config(user).a2a_agents == (SELECTED,)
    assert load_admin_config(admin).a2a_credentials == (IDENTITY,)
    agent = CliAgent(tmp_path, ScriptedModel(), (), network=NETWORK, a2a_agents=(SELECTED,))
    assert agent._a2a_clients[NAME].identity is None
    with pytest.raises(ValueError, match="nicht erlaubt"):
        CliAgent(tmp_path, ScriptedModel(), (), a2a_agents=(SELECTED,), a2a_credentials=(IDENTITY,))
    workspace = tmp_path / ".cli-agent"
    workspace.mkdir()
    (workspace / "project.toml").write_text(user.read_text(), encoding="utf-8")
    assert load_config(user, workspace=tmp_path).a2a_agents == (SELECTED,)


@pytest.mark.parametrize("origin", ["http://localhost:8443", "http://agent.example:8443",
                                    "https://user@agent.example", "https://agent.example?x=y"])
def test_disallowed_origins(origin):
    with pytest.raises(ValueError):
        identity = A2ACredential("test", origin + "/a2a", "TOKEN")
        a2a_client.validate_a2a_url(identity.url, NetworkConfig(a2a_allowed_hosts=("localhost", "agent.example")))


def test_explicit_loopback_and_reserved_frontend_namespace():
    origin = "http://127.0.0.1:8443"
    identity = A2ACredential("test", origin + "/a2a", "TOKEN")
    network = NetworkConfig(a2a_allowed_hosts=("127.0.0.1",))
    assert a2a_client.validate_a2a_url(identity.url, network) == identity.url
    with pytest.raises(ValueError):
        normalize_frontend_tools([{"name": NAME, "description": "fake"}], server_names=set())


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["none", "wrong-path", "wrong-name", "exact"])
async def test_discovered_endpoint_and_optional_credentials(monkeypatch, card, binding):
    # A same-origin RPC path may be discovered without admin registration;
    # neither a different path nor a different agent name receives credentials.
    card["supportedInterfaces"][0]["url"] = ORIGIN + "/discovered"
    identity = {
        "none": None,
        "wrong-path": IDENTITY,
        "wrong-name": replace(IDENTITY, name="other", url=ORIGIN + "/discovered"),
        "exact": replace(IDENTITY, url=ORIGIN + "/discovered"),
    }[binding]
    monkeypatch.setenv(IDENTITY.bearer_token_env, TOKEN)

    async def handler(request):
        if request.method == "GET":
            raw = json.dumps(card).encode()
        else:
            assert str(request.url) == ORIGIN + "/discovered"
            assert request.headers.get("authorization") == ("Bearer " + TOKEN if binding == "exact" else None)
            raw = json.dumps({"jsonrpc": "2.0", "id": json.loads(request.content)["id"],
                              "result": {"message": {"role": "ROLE_AGENT", "messageId": "1",
                                                     "parts": [{"text": "OK"}]}}}).encode()
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=httpx.ByteStream(raw))

    requests = use_transport(monkeypatch, httpx.MockTransport(handler))
    client = A2AClient(SELECTED, identity, NETWORK)
    await client.discover()
    assert await client.ask({"message": QUESTION}) == "OK"
    assert len(requests) == 2 and "authorization" not in requests[0].headers


def test_project_a2a_list_replaces_user_list_and_rejects_credentials(tmp_path):
    user = tmp_path / "config.toml"
    user.write_text(f'[[a2a_agents]]\nname="authmanager"\ncard_url="{SELECTED.card_url}"\n', encoding="utf-8")
    project = tmp_path / ".cli-agent"
    project.mkdir()
    path = project / "project.toml"
    path.write_text(f'[[a2a_agents]]\nname="other"\ncard_url="{SELECTED.card_url}"\n', encoding="utf-8")
    assert [a.name for a in load_config(user, workspace=tmp_path).a2a_agents] == ["other"]
    with path.open("a", encoding="utf-8") as handle:
        handle.write('bearer_token_env="SECRET"\n')
    with pytest.raises(ValueError):
        load_config(user, workspace=tmp_path)


@pytest.mark.asyncio
async def test_generic_a2a_coordination_rule_only_with_available_tools(tmp_path, monkeypatch, card):
    rule = ("When delegating tasks to external agents, identify their capabilities and information "
            "requirements from their tool descriptions. Resolve dependencies between delegated "
            "tasks and use intermediate results as input for subsequent delegations when necessary.")
    app = a2a_server.create_app(card, TOKEN.encode(), AsyncMock())
    use_transport(monkeypatch, httpx.ASGITransport(app=app))
    agent = make_agent(tmp_path)
    assert rule not in agent._build_system_prompt()
    async with agent:
        assert rule in agent._build_system_prompt()
        agent.set_tool_enabled(NAME, enabled=False)
        assert rule not in agent._build_system_prompt()
        agent.set_tool_enabled(NAME, enabled=True)
        assert rule in agent._build_system_prompt()

    restricted = make_agent(tmp_path, allowed=())
    async with restricted:
        assert rule not in restricted._build_system_prompt()


def task_response(envelope):
    return httpx.Response(200, headers={"content-type": "application/json"},
                          stream=httpx.ByteStream(json.dumps(envelope).encode()))


@pytest.mark.asyncio
async def test_task_submission_polling_and_text_artifacts(monkeypatch, card):
    """FastA2A-style Task on SendMessage followed by GetTask snapshots."""
    monkeypatch.setenv(IDENTITY.bearer_token_env, TOKEN)
    monkeypatch.setattr(a2a_client, "TASK_POLL_INTERVAL_SECONDS", 0)
    states = ["TASK_STATE_SUBMITTED", "TASK_STATE_WORKING", "TASK_STATE_COMPLETED"]

    def task(state):
        return {"id": "remote-task-1", "contextId": "remote-context-1",
                "status": {"state": state},
                "artifacts": ([{"artifactId": "answer", "parts": [
                    {"text": "The identifier is "}, {"text": "NOVA-417."}]}]
                    if state == "TASK_STATE_COMPLETED" else [])}

    async def handler(request):
        payload = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        assert request.headers["A2A-Version"] == "1.0"
        if payload["method"] == "SendMessage":
            assert payload["params"]["message"]["role"] == "ROLE_USER"
            content = {"task": task(states.pop(0))}
        else:
            assert payload["method"] == "GetTask"
            assert payload["params"] == {"id": "remote-task-1"}
            content = task(states.pop(0))
        return task_response({"jsonrpc": "2.0", "id": payload["id"], "result": content})

    requests = use_transport(monkeypatch, httpx.MockTransport(handler))
    client = A2AClient(SELECTED, IDENTITY, NETWORK)
    client.description = a2a_client.card_description(card)
    client.endpoint_url = IDENTITY.url
    assert await client.ask({"message": QUESTION}) == "The identifier is \nNOVA-417."
    assert [json.loads(r.content)["method"] for r in requests] == [
        "SendMessage", "GetTask", "GetTask"]
    assert not states


@pytest.mark.asyncio
async def test_completed_task_needs_no_poll(monkeypatch, card):
    monkeypatch.setenv(IDENTITY.bearer_token_env, TOKEN)

    async def handler(request):
        payload = json.loads(request.content)
        assert payload["method"] == "SendMessage"
        return task_response({"jsonrpc": "2.0", "id": payload["id"],
                                          "result": {"task": {"id": "t1",
                                              "status": {"state": "TASK_STATE_COMPLETED"},
                                              "artifacts": [{"parts": [{"text": "finished"}]}]}}})

    requests = use_transport(monkeypatch, httpx.MockTransport(handler))
    client = A2AClient(SELECTED, IDENTITY, NETWORK)
    client.description, client.endpoint_url = a2a_client.card_description(card), IDENTITY.url
    assert await client.ask({"message": QUESTION}) == "finished"
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [
    "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED",
    "TASK_STATE_INPUT_REQUIRED", "TASK_STATE_AUTH_REQUIRED", "unexpected", [], {}, None,
])
async def test_unusable_task_states_fail_closed(monkeypatch, card, state):
    monkeypatch.setenv(IDENTITY.bearer_token_env, TOKEN)
    async def handler(request):
        payload = json.loads(request.content)
        return task_response({"jsonrpc": "2.0", "id": payload["id"],
                                          "result": {"task": {
                                              "id": "t1", "status": {"state": state}}}})
    requests = use_transport(monkeypatch, httpx.MockTransport(handler))
    client = A2AClient(SELECTED, IDENTITY, NETWORK)
    client.description, client.endpoint_url = a2a_client.card_description(card), IDENTITY.url
    with pytest.raises(A2AError) as error:
        await client.ask({"message": QUESTION})
    assert TOKEN not in str(error.value)
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "expected"), [
    ("different-id", "identifier changed"), ("binary", "text artifacts"),
    ("empty", "answer is empty"), ("wrong-rpc-id", "response identity"),
    ("error", "reported an error"), ("reflected-token", "credential material"),
    ("redirect", "unsuccessful HTTP status"),
])
async def test_task_poll_malformed_or_unsupported_result(monkeypatch, card, change, expected):
    monkeypatch.setenv(IDENTITY.bearer_token_env, TOKEN)
    monkeypatch.setattr(a2a_client, "TASK_POLL_INTERVAL_SECONDS", 0)

    async def handler(request):
        payload = json.loads(request.content)
        if payload["method"] == "SendMessage":
            result = {"task": {"id": "t1", "status": {"state": "TASK_STATE_WORKING"}}}
        else:
            if change == "redirect":
                return httpx.Response(307, headers={"Location": "https://evil.example/a2a"})
            result = {"id": "t2" if change == "different-id" else "t1",
                      "status": {"state": "TASK_STATE_COMPLETED"},
                      "artifacts": [{"parts": [
                          {"raw": "aGVsbG8="} if change == "binary" else
                          {"text": "" if change == "empty" else TOKEN if change == "reflected-token" else "OK"}]}]}
        envelope = {"jsonrpc": "2.0",
                    "id": "wrong" if change == "wrong-rpc-id" and
                                  payload["method"] == "GetTask" else payload["id"],
                    "result": result}
        if change == "error" and payload["method"] == "GetTask":
            envelope = {"jsonrpc": "2.0", "id": payload["id"],
                        "error": {"code": -32001, "message": TOKEN}}
        return task_response(envelope)

    requests = use_transport(monkeypatch, httpx.MockTransport(handler))
    client = A2AClient(SELECTED, IDENTITY, NETWORK)
    client.description, client.endpoint_url = a2a_client.card_description(card), IDENTITY.url
    with pytest.raises(A2AError, match=expected) as error:
        await client.ask({"message": QUESTION})
    assert TOKEN not in str(error.value)
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_task_poll_time_budget(monkeypatch, card):
    monkeypatch.setenv(IDENTITY.bearer_token_env, TOKEN)
    monkeypatch.setattr(a2a_client, "TASK_POLL_INTERVAL_SECONDS", 0.02)

    async def handler(request):
        payload = json.loads(request.content)
        result = ({"task": {"id": "t1", "status": {"state": "TASK_STATE_WORKING"}}}
                  if payload["method"] == "SendMessage"
                  else {"id": "t1", "status": {"state": "TASK_STATE_WORKING"}})
        return task_response({"jsonrpc": "2.0", "id": payload["id"], "result": result})

    requests = use_transport(monkeypatch, httpx.MockTransport(handler))
    client = A2AClient(replace(SELECTED, timeout_seconds=1), IDENTITY, NETWORK)
    client.description, client.endpoint_url = a2a_client.card_description(card), IDENTITY.url
    with pytest.raises(A2AError, match="time limit|timed out"):
        await client.ask({"message": QUESTION})
    assert len(requests) >= 2
    assert sum(json.loads(r.content)["method"] == "SendMessage" for r in requests) == 1

@pytest.mark.asyncio
@pytest.mark.parametrize("task_id", ["", "\ud800", "x" * 257, "bad\n", [], TOKEN])
async def test_invalid_task_id_never_polled(monkeypatch, card, task_id):
    monkeypatch.setenv(IDENTITY.bearer_token_env, TOKEN)

    async def handler(request):
        payload = json.loads(request.content)
        return task_response({"jsonrpc": "2.0", "id": payload["id"], "result": {
            "task": {"id": task_id, "status": {"state": "TASK_STATE_WORKING"}}}})

    requests = use_transport(monkeypatch, httpx.MockTransport(handler))
    client = A2AClient(SELECTED, IDENTITY, NETWORK)
    client.description, client.endpoint_url = a2a_client.card_description(card), IDENTITY.url
    with pytest.raises(A2AError, match="identifier|credential material"):
        await client.ask({"message": QUESTION})
    assert len(requests) == 1
