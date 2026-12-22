"""A2A transport, configuration and common execution-policy regression tests."""
import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from cli_agent.interfaces import a2a_server as a2a

URL = "https://agent.example:8443"
TOKEN = b"a" * 64
HEADERS = {"Authorization": "Bearer " + TOKEN.decode(), "A2A-Version": "1.0"}


@pytest.fixture
def card_file(tmp_path):
    path = tmp_path / "agent-card.toml"
    path.write_text(
        '[agent]\nname = "AuthManager"\ndescription = "Knowledge agent"\n'
        '[[skills]]\nid = "architecture"\nname = "Architecture"\n'
        'description = "Answers questions"\ntags = ["architecture"]\n', encoding="utf-8",
    )
    return path


def request(text="How does AuthManager work?"):
    return {"jsonrpc": "2.0", "id": 7, "method": "SendMessage",
            "params": {"message": {"messageId": "m1", "role": "ROLE_USER",
                                    "parts": [{"text": text}]}}}


def client(card_file, answer, **kwargs):
    app = a2a.create_app(a2a.load_card(card_file, URL + "/a2a"), TOKEN, answer, **kwargs)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=URL)


@pytest.mark.asyncio
async def test_public_card_and_stateless_message(card_file):
    answer = AsyncMock(side_effect=["First answer, source: OKF/index.md", "Second answer"])
    async with client(card_file, answer) as http:
        card = (await http.get(a2a.CARD_PATH)).json()
        assert card["supportedInterfaces"] == [{"url": URL + "/a2a", "protocolBinding": "JSONRPC",
                                                "protocolVersion": "1.0"}]
        assert card["securityRequirements"] == [{"schemes": {"bearer": {"list": []}}}]
        assert card["skills"][0]["id"] == "architecture"
        assert not card["capabilities"]["streaming"]
        first = (await http.post("/a2a", json=request("First"), headers=HEADERS)).json()
        second = (await http.post("/a2a", json=request("Second"), headers=HEADERS)).json()
    assert first["id"] == 7
    assert first["result"]["message"]["role"] == "ROLE_AGENT"
    assert first["result"]["message"]["parts"] == [{"text": "First answer, source: OKF/index.md"}]
    assert first["result"]["message"]["messageId"] != second["result"]["message"]["messageId"]
    assert [call.args for call in answer.await_args_list] == [("First",), ("Second",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,status", [
    ({}, 401), ({"Authorization": "Bearer incorrect"}, 401),
    ({**HEADERS, "Host": "evil.example"}, 403),
    ({**HEADERS, "Origin": "https://evil.example"}, 403),
    ({**HEADERS, "X-Forwarded-Host": "evil.example"}, 403),
    ({**HEADERS, "Content-Type": "text/plain"}, 415),
    ({**HEADERS, "Content-Encoding": "gzip"}, 415),
])
async def test_transport_rejects_before_execution(card_file, headers, status):
    answer = AsyncMock()
    async with client(card_file, answer) as http:
        response = await http.post("/a2a", json=request(), headers=headers)
    assert response.status_code == status
    answer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change,code", [
    ("local-command", -32602), ("file-part", -32005), ("role", -32602),
    ("workspace", -32602), ("task", -32001), ("context", -32004),
    ("stream", -32004), ("push", -32003), ("immediate", -32004),
    ("version", -32009), ("surrogate", -32602), ("unknown", -32601),
])
async def test_unsupported_messages(card_file, change, code):
    answer = AsyncMock()
    value = request()
    message = value["params"]["message"]
    headers = dict(HEADERS)
    if change == "local-command":
        message["parts"] = [{"text": "enable os"}]
    elif change == "file-part":
        message["parts"] = [{"url": "https://evil.example/file"}]
    elif change == "role":
        message["role"] = "ROLE_AGENT"
    elif change == "workspace":
        value["params"]["workspace"] = "/etc"
    elif change == "task":
        message["taskId"] = "unknown"
    elif change == "context":
        message["contextId"] = "unknown"
    elif change == "stream":
        value["method"] = "SendStreamingMessage"
    elif change == "push":
        value["params"]["configuration"] = {"taskPushNotificationConfig": {}}
    elif change == "immediate":
        value["params"]["configuration"] = {"returnImmediately": True}
    elif change == "version":
        headers["A2A-Version"] = "0.3"
    elif change == "surrogate":
        message["parts"] = [{"text": "\ud800"}]
    else:
        value["method"] = "other"
    async with client(card_file, answer) as http:
        response = await http.post("/a2a", content=json.dumps(value),
                                   headers={**headers, "Content-Type": "application/json"})
    assert response.json()["error"]["code"] == code
    answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_body_limits_parse_errors_and_notifications(card_file):
    answer = AsyncMock()
    async with client(card_file, answer) as http:
        headers = {**HEADERS, "Content-Type": "application/json"}
        for raw, code in [(b'{"id":1,"id":2}', -32700), (b"{", -32700),
                          (b"[]", -32600), (b"x" * (a2a.MAX_REQUEST_BYTES + 1), -32600)]:
            response = await http.post("/a2a", content=raw, headers=headers)
            assert response.json()["error"]["code"] == code
        value = request()
        del value["id"]
        assert (await http.post("/a2a", json=value, headers=HEADERS)).status_code == 204
    answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_and_internal_errors_are_sanitized(card_file):
    async def slow(_prompt):
        await asyncio.sleep(10)

    async with client(card_file, slow, request_timeout=0.01) as http:
        response = await http.post("/a2a", json=request(), headers=HEADERS)
        assert response.json()["error"]["message"] == "Agent execution timed out."
    async with client(card_file, AsyncMock(side_effect=RuntimeError("secret details"))) as http:
        response = await http.post("/a2a", json=request(), headers=HEADERS)
        assert response.json()["error"]["message"] == "Agent execution failed."
        assert "secret details" not in response.text


@pytest.mark.asyncio
async def test_only_one_active_request(card_file):
    entered, finish = asyncio.Event(), asyncio.Event()

    async def answer(_prompt):
        entered.set()
        await finish.wait()
        return "ok"

    async with client(card_file, answer) as http:
        first = asyncio.create_task(http.post("/a2a", json=request(), headers=HEADERS))
        await entered.wait()
        try:
            second = await http.post("/a2a", json=request(), headers=HEADERS)
            assert second.status_code == 429
        finally:
            finish.set()
        assert (await first).json()["result"]["message"]["parts"] == [{"text": "ok"}]


def arguments(tmp_path, card_file, *extra):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    paths = {}
    for name in ("cert", "key", "token"):
        paths[name] = tmp_path / name
        paths[name].write_bytes(TOKEN if name == "token" else b"fixture")
    return a2a.build_parser().parse_args([
        "--workspace", str(workspace), "--card", str(card_file),
        "--tls-cert", str(paths["cert"]), "--tls-key", str(paths["key"]),
        "--token-file", str(paths["token"]), *extra,
    ])


@pytest.mark.asyncio
async def test_shared_runtime_receives_operator_options_and_approvals(tmp_path, card_file, monkeypatch):
    args = arguments(tmp_path, card_file, "--config", "agent.toml", "--model", "selected",
                     "--with-os-write", "--with-data", "--with-mcp", "approved",
                     "--skill", "pdf", "--exclude-path", "private",
                     "--add-web-context", "https://docs.example",
                     "--add-file-context", "README.md", "--approve-tool", "os__write_file",
                     "--host", "0.0.0.0", "--public-url", URL + "/a2a")
    policy = SimpleNamespace(security_audit_enabled=False)
    monkeypatch.setattr(a2a, "load_admin_config", lambda: policy)
    run = AsyncMock(return_value=SimpleNamespace(answer="answer"))
    monkeypatch.setattr(a2a, "run_once", run)
    app, cert, key = a2a.build_server(args)
    assert cert == args.tls_cert and key == args.tls_key
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=URL) as http:
        assert (await http.post("/a2a", json=request("one"), headers=HEADERS)).status_code == 200
        assert (await http.post("/a2a", json=request("two"), headers=HEADERS)).status_code == 200
    assert run.await_count == 2
    one, two = [call.args[0] for call in run.await_args_list]
    assert (one.prompt, two.prompt) == ("one", "two")
    assert one.workspace == args.workspace and one.model == "selected"
    assert one.workspace_access == "write" and one.with_data
    assert one.with_mcp == ("approved",) and one.initial_skills == ("pdf",)
    assert one.excluded_paths == (Path("private"),)
    assert one.context_files == (Path("README.md"),)
    assert one.add_web_context == ("https://docs.example",)
    assert await one.approval_callback("os__write_file", {}) is True
    assert await one.approval_callback("other", {}) is False
    assert run.await_args.kwargs["dependencies"].load_admin_config() is policy


def test_default_and_read_access(tmp_path, card_file):
    args = arguments(tmp_path, card_file)
    assert a2a.execution_options(args).workspace_access is None
    assert a2a._public_url(args) == "https://127.0.0.1:8443/a2a"
    args = arguments(tmp_path, card_file, "--with-os-read", "--context-file", "readme")
    assert a2a.execution_options(args).workspace_access == "read"
    assert a2a.execution_options(args).context_files == (Path("readme"),)


@pytest.mark.parametrize("host,url", [
    ("0.0.0.0", None), ("host.example", URL + "/a2a"),
    ("127.0.0.1", "http://agent.example:8443/a2a"),
    ("127.0.0.1", "https://0.0.0.0:8443/a2a"),
    ("127.0.0.1", "https://[::]:8443/a2a"),
    ("127.0.0.1", "https://[0:0:0:0:0:0:0:0]:8443/a2a"),
    ("127.0.0.1", URL + "/a2a?x=1"),
    ("127.0.0.1", "https://user@agent.example:8443/a2a"),
    ("127.0.0.1", "https://agent.example:9999/a2a"),
])
def test_invalid_public_url(host, url):
    with pytest.raises(ValueError):
        a2a._public_url(argparse.Namespace(host=host, public_url=url, port=8443))


def test_secret_inside_workspace_rejected(tmp_path, card_file, monkeypatch):
    args = arguments(tmp_path, card_file)
    secret = args.workspace / "token"
    secret.write_bytes(TOKEN)
    args.token_file = secret
    monkeypatch.setattr(a2a, "load_admin_config", lambda: SimpleNamespace())
    with pytest.raises(ValueError, match="outside the workspace"):
        a2a.build_server(args)


def test_card_rejects_technical_overrides(card_file):
    with card_file.open("a", encoding="utf-8") as handle:
        handle.write('url = "https://evil.example"\n')
    with pytest.raises(ValueError):
        a2a.load_card(card_file, URL + "/a2a")


def test_token_validation(tmp_path):
    path = tmp_path / "token"
    path.write_bytes(b"short")
    with pytest.raises(ValueError, match="Invalid A2A bearer"):
        a2a._read_token(path)


@pytest.mark.parametrize("host,url,port,expected", [
    ("127.0.0.1", None, 8443, "http://127.0.0.1:8443/a2a"),
    ("127.0.0.1", "http://127.0.0.1:80/a2a", 80, "http://127.0.0.1/a2a"),
    ("::1", None, 8443, "http://[::1]:8443/a2a"),
])
def test_insecure_loopback_public_url(host, url, port, expected):
    args = argparse.Namespace(host=host, public_url=url, port=port, allow_insecure_localhost=True)
    assert a2a._public_url(args) == expected


@pytest.mark.parametrize("host,url", [
    ("0.0.0.0", "http://127.0.0.1:8443/a2a"),
    ("::", "http://[::1]:8443/a2a"),
    ("192.168.1.2", "http://192.168.1.2:8443/a2a"),
    ("127.0.0.1", "http://agent.example:8443/a2a"),
    ("127.0.0.1", "http://localhost:8443/a2a"),
    ("127.0.0.1", "http://[::1]:8443/a2a"),
    ("127.0.0.1", "https://127.0.0.1:8443/a2a"),
])
def test_insecure_rejects_nonmatching_loopback_endpoint(host, url):
    args = argparse.Namespace(host=host, public_url=url, port=8443, allow_insecure_localhost=True)
    with pytest.raises(ValueError):
        a2a._public_url(args)


@pytest.mark.asyncio
async def test_insecure_loopback_still_requires_bearer_and_rejects_remote_peer(tmp_path, card_file, monkeypatch):
    args = arguments(tmp_path, card_file, "--allow-insecure-localhost")
    args.tls_cert = args.tls_key = None
    monkeypatch.setattr(a2a, "load_admin_config", lambda: SimpleNamespace(security_audit_enabled=False))
    run = AsyncMock(return_value=SimpleNamespace(answer="local answer"))
    monkeypatch.setattr(a2a, "run_once", run)
    app, cert, key = a2a.build_server(args)
    assert cert is None and key is None
    origin = "http://127.0.0.1:8443"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as http:
        assert (await http.get(a2a.CARD_PATH)).json()["supportedInterfaces"][0]["url"] == origin + "/a2a"
        assert (await http.post("/a2a", json=request())).status_code == 401
        assert (await http.post("/a2a", json=request(), headers={**HEADERS, "Host": "evil.example"})).status_code == 403
        assert (await http.post("/a2a", json=request(), headers={**HEADERS, "Origin": origin})).status_code == 403
        assert (await http.post("/a2a", json=request(), headers=HEADERS)).json()["result"]["message"]["parts"] == [{"text": "local answer"}]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("192.0.2.1", 4321)), base_url=origin) as http:
        assert (await http.get(a2a.CARD_PATH)).status_code == 403
        assert (await http.post("/a2a", json=request(), headers=HEADERS)).status_code == 403
    run.assert_awaited_once()


def test_tls_files_required_unless_explicit_http(tmp_path, card_file, monkeypatch):
    monkeypatch.setattr(a2a, "load_admin_config", lambda: SimpleNamespace())
    args = arguments(tmp_path, card_file)
    args.tls_key = None
    with pytest.raises(ValueError, match="HTTPS requires"):
        a2a.build_server(args)
    args = arguments(tmp_path, card_file, "--allow-insecure-localhost")
    with pytest.raises(ValueError, match="Do not combine"):
        a2a.build_server(args)


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
async def test_explicit_no_auth_local_server(tmp_path, card_file, monkeypatch, host):
    args = a2a.build_parser().parse_args([
        "--workspace", str(tmp_path), "--card", str(card_file),
        "--host", host, "--allow-insecure-localhost", "--no-auth",
    ])
    monkeypatch.setattr(a2a, "load_admin_config", lambda: SimpleNamespace(security_audit_enabled=False))
    run = AsyncMock(return_value=SimpleNamespace(answer="local answer"))
    monkeypatch.setattr(a2a, "run_once", run)
    app, cert, key = a2a.build_server(args)
    assert cert is None and key is None
    origin = "http://" + ("[" + host + "]" if ":" in host else host) + ":8443"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 1234)), base_url=origin) as http:
        card = (await http.get(a2a.CARD_PATH)).json()
        assert "securitySchemes" not in card and "securityRequirements" not in card
        assert (await http.post("/a2a", json=request(), headers={"A2A-Version": "1.0"})).json()["result"]["message"]["parts"] == [{"text": "local answer"}]
        assert (await http.post("/a2a", json=request(), headers={"A2A-Version": "1.0", "Origin": origin})).status_code == 403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("192.0.2.1", 1234)), base_url=origin) as http:
        assert (await http.post("/a2a", json=request(), headers={"A2A-Version": "1.0"})).status_code == 403
    run.assert_awaited_once()


@pytest.mark.parametrize("host,url", [
    ("192.0.2.1", "https://192.0.2.1:8443/a2a"),
    ("127.0.0.1", "https://agent.example:8443/a2a"),
])
def test_no_auth_rejects_nonmatching_loopback(host, url):
    args = argparse.Namespace(host=host, public_url=url, port=8443, no_auth=True)
    with pytest.raises(ValueError):
        a2a._public_url(args)


def test_no_auth_cannot_be_implicit_or_combined_with_token(card_file):
    required = ["--card", str(card_file)]
    for extra in ([], ["--no-auth", "--token-file", "token.txt"]):
        with pytest.raises(SystemExit):
            a2a.build_parser().parse_args(required + extra)
