from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator

import pytest

import cli_agent.context.web_context as web_context_module
from cli_agent.context.web_context import fetch_web_context


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _send(self, status: int, body: bytes = b"", **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler contract
        if self.path == "/start":
            self._send(302, Location="/final")
            return
        if self.path == "/final":
            self._send(
                200,
                b"transport test content",
                Content_Type="text/plain; charset=utf-8",
            )
            return
        if self.path == "/cookie-start":
            self._send(302, Location="/cookie-final", Set_Cookie="session=demo; Path=/")
            return
        if self.path == "/cookie-final":
            if self.headers.get("Cookie") != "session=demo":
                self._send(403, b"missing session", Content_Type="text/plain")
                return
            self._send(200, b"session accepted", Content_Type="text/plain")
            return
        if self.path.startswith("/redirect/"):
            number = int(self.path.rsplit("/", 1)[1])
            self._send(302, Location=f"/redirect/{number + 1}")
            return
        if self.path == "/oversized":
            self._send(
                200,
                b"x" * 64,
                Content_Type="text/plain; charset=utf-8",
            )
            return
        self._send(404, b"not found", Content_Type="text/plain")


@contextmanager
def _http_server() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_fetch_web_context_follows_real_local_redirect() -> None:
    with _http_server() as base_url:
        context = asyncio.run(
            fetch_web_context(
                f"{base_url}/start",
                allowed_hosts=("127.0.0.1",),
            )
        )

    assert context.requested_url == f"{base_url}/start"
    assert context.final_url == f"{base_url}/final"
    assert context.content == "transport test content"
    assert context.truncated is False


def test_fetch_web_context_preserves_redirect_cookies_only_within_fetch() -> None:
    import httpx

    with _http_server() as base_url:
        context = asyncio.run(
            fetch_web_context(
                f"{base_url}/cookie-start",
                allowed_hosts=("127.0.0.1",),
            )
        )
        assert context.final_url == f"{base_url}/cookie-final"
        assert context.content == "session accepted"

        # Independent fetches must not inherit the previous session cookie.
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            asyncio.run(
                fetch_web_context(
                    f"{base_url}/cookie-final",
                    allowed_hosts=("127.0.0.1",),
                )
            )
        assert exc_info.value.response.status_code == 403


def test_fetch_web_context_revalidates_redirect_target() -> None:
    with _http_server() as base_url:
        port = base_url.rsplit(":", 1)[1]
        redirecting_url = f"{base_url}/start"

        original = _Handler.do_GET

        def redirect_to_localhost(self: _Handler) -> None:
            if self.path == "/start":
                self._send(302, Location=f"http://localhost:{port}/final")
                return
            original(self)

        _Handler.do_GET = redirect_to_localhost
        try:
            with pytest.raises(ValueError, match="Host.*nicht erlaubt"):
                asyncio.run(
                    fetch_web_context(
                        redirecting_url,
                        allowed_hosts=("127.0.0.1",),
                    )
                )
        finally:
            _Handler.do_GET = original


def test_fetch_web_context_enforces_redirect_limit_on_real_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_context_module, "MAX_WEB_REDIRECTS", 2)

    with _http_server() as base_url:
        with pytest.raises(ValueError, match="Too many redirects in web context\\."):
            asyncio.run(
                fetch_web_context(
                    f"{base_url}/redirect/0",
                    allowed_hosts=("127.0.0.1",),
                )
            )


def test_fetch_web_context_enforces_streaming_response_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_context_module, "MAX_WEB_RESPONSE_BYTES", 16)

    with _http_server() as base_url:
        with pytest.raises(ValueError, match="16 Bytes"):
            asyncio.run(
                fetch_web_context(
                    f"{base_url}/oversized",
                    allowed_hosts=("127.0.0.1",),
                )
            )


@pytest.mark.parametrize(("status", "headers", "body", "error"), [
    (302, {"location": "https://outside.example/steal"}, b"", "redirect"),
    (200, {"content-type": "text/html"}, b"<html/>", "JSON-Inhalt"),
    (200, {"content-type": "application/json"}, b"{invalid", "invalid JSON"),
    (200, {"content-type": "application/json"}, b"[]", "JSON object"),
    (200, {"content-type": "application/json"}, b'{"ok":true}', None),
])
def test_confluence_transport_checks_response_and_never_forwards_pat(
    monkeypatch, status, headers, body, error,
):
    import ssl
    import httpx
    from cli_agent.settings.admin_config import WebProviderConfig

    requests = []
    real_client = httpx.AsyncClient

    def handle(request):
        requests.append(request)
        return httpx.Response(status, headers=headers, content=body)

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        context = kwargs["verify"]
        assert context.minimum_version == ssl.TLSVersion.TLSv1_2
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(web_context_module.httpx, "AsyncClient", client)
    provider = WebProviderConfig("confluence", "https://docs.example/wiki", "TEST_PAT")

    async def call():
        return await web_context_module._confluence_get_json(
            "https://docs.example/wiki/rest/api/content/1",
            provider=provider, allowed_hosts=("docs.example",), token="synthetic-pat",
        )

    if error:
        with pytest.raises(ValueError, match=error):
            asyncio.run(call())
    else:
        assert asyncio.run(call()) == {"ok": True}
    assert len(requests) == 1
    assert requests[0].url.host == "docs.example"
    assert requests[0].headers["authorization"] == "Bearer synthetic-pat"
