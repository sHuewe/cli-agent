"""Wire-level assertions for the production native provider transport."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cli_agent.models.model_factory import create_model_client
from cli_agent.settings.config import ModelConfig


@pytest.mark.asyncio
async def test_native_openai_does_not_send_ambient_credentials_or_use_proxy(monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            requests.append(dict((k.lower(), v) for k, v in self.headers.items()))
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({
                "id": "test", "object": "chat.completion", "created": 1700000000,
                "model": "contract", "choices": [{"index": 0, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "done"}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("OPENAI_API_KEY", "ambient-secret")
        monkeypatch.setenv("OPENAI_ORG_ID", "ambient-org")
        monkeypatch.setenv("OPENAI_PROJECT_ID", "ambient-project")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("NO_PROXY", "")
        client = create_model_client(ModelConfig(
            provider="openai", model="contract",
            base_url=f"http://127.0.0.1:{server.server_address[1]}/v1"))
        result = await client.chat([{"role": "user", "content": "test"}], [])
        assert result["content"] == "done"
        assert len(requests) == 1
        for key in ("authorization", "openai-organization", "openai-project"):
            assert key not in requests[0]
        assert client.last_usage.total_tokens == 3
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
