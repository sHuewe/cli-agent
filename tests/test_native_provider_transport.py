"""Wire-level assertions for the production native provider transport."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cli_agent.models.model_factory import create_model_client
from cli_agent.settings.config import ModelConfig


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_native_provider_does_not_send_ambient_credentials_or_use_proxy(monkeypatch, provider):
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
            provider=provider, model="contract",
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


@pytest.fixture
def native_provider():
    """Real loopback provider that can return arbitrary HTTP 200 envelopes."""
    responses = []
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps(responses.pop(0)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = create_model_client(ModelConfig(
            provider="openai", model="contract",
            base_url=f"http://127.0.0.1:{server.server_address[1]}/v1"))
        yield client, responses, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _completion():
    return {
        "id": "test", "object": "chat.completion", "created": 1700000000,
        "model": "contract", "choices": [{"index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": "done"}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    {"code": 408, "message": "Gateway timeout"},
    {"code": "429"},
    {"code": 503},
    {"type": "upstream_timeout"},
])
async def test_native_http_200_embedded_transient_error_retries_only_request(native_provider, error):
    from cli_agent.models.model import ModelRetryPolicy, RetryingModelClient, TokenUsage

    raw, responses, requests = native_provider
    responses.extend([{"error": error}, _completion()])
    client = RetryingModelClient(raw, ModelRetryPolicy(
        max_attempts=2, initial_delay_seconds=0, max_delay_seconds=0))
    messages = [{"role": "user", "content": "test"}]
    assert (await client.chat(messages, []))["content"] == "done"
    assert len(requests) == 2
    assert requests[0] == requests[1]
    assert not responses
    assert raw.usage_history == [TokenUsage(2, 1, 3)]
    assert messages == [{"role": "user", "content": "test"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    {"code": 400, "message": "invalid request"},
    {"code": 401, "type": "timeout"},
    {"message": "Gateway timeout"},
    {"code": True},
    {"type": ["timeout"]},
])
async def test_native_http_200_embedded_non_transient_error_is_not_retried(native_provider, error):
    from cli_agent.models.model import ModelRetryPolicy, RetryingModelClient
    from cli_agent.models.openai_client import OpenAIError

    raw, responses, requests = native_provider
    responses.extend([{"error": error}, _completion()])
    client = RetryingModelClient(raw, ModelRetryPolicy(
        max_attempts=2, initial_delay_seconds=0, max_delay_seconds=0))
    with pytest.raises(OpenAIError) as exc:
        await client.chat([{"role": "user", "content": "test"}], [])
    assert not exc.value.retryable
    assert len(requests) == 1
    assert raw.usage_history == []
    assert len(responses) == 1


@pytest.mark.asyncio
async def test_native_embedded_error_classification_respects_response_size_limit(native_provider, monkeypatch):
    from cli_agent.models.model import ModelRetryPolicy, RetryingModelClient
    from cli_agent.models.openai_client import OpenAIError

    # A provider error otherwise eligible for retry must not bypass the size
    # cap just because it has HTTP status 200.
    monkeypatch.setattr("cli_agent.native.provider.MAX_MODEL_RESPONSE_BYTES", 128)
    raw, responses, requests = native_provider
    responses.extend([
        {"error": {"code": 408, "message": "x" * 256}},
        _completion(),
    ])
    client = RetryingModelClient(raw, ModelRetryPolicy(
        max_attempts=2, initial_delay_seconds=0, max_delay_seconds=0))
    with pytest.raises(OpenAIError, match="byte limit") as exc:
        await client.chat([{"role": "user", "content": "test"}], [])
    assert not exc.value.retryable
    assert len(requests) == 1
    assert raw.usage_history == []
    assert len(responses) == 1
