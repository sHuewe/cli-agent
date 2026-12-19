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


@pytest.fixture(params=["openai", "ollama"])
def native_provider(request):
    """Real loopback provider that can return arbitrary HTTP 200 envelopes."""
    responses = []
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            response = responses.pop(0)
            status, payload = response if isinstance(response, tuple) else (200, response)
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = create_model_client(ModelConfig(
            provider=request.param, model="contract",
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

@pytest.mark.asyncio
async def test_native_provider_context_guard_does_not_set_server_context(native_provider):
    from cli_agent.models.model import CONTEXT_LIMIT_MARGIN, ContextLimitReachedError, TokenUsage

    raw, responses, requests = native_provider
    raw.context_length = 2 + CONTEXT_LIMIT_MARGIN
    responses.append(_completion())
    messages = [{"role": "user", "content": "test"}]
    with pytest.raises(ContextLimitReachedError, match="model response was discarded"):
        await raw.chat(messages, [])
    assert raw.usage_history == [TokenUsage(2, 1, 3)]
    assert "options" not in requests[0] and "num_ctx" not in requests[0]
    with pytest.raises(ContextLimitReachedError):
        await raw.chat(messages, [])
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status,retryable", [(408, True), (500, True), (504, True), (400, False)])
async def test_native_provider_http_status_classification(native_provider, status, retryable):
    from cli_agent.models.model import ModelRequestError

    raw, responses, requests = native_provider
    responses.append((status, {"error": {"message": "synthetic"}}))
    with pytest.raises(ModelRequestError, match=f"HTTP {status}") as exc:
        await raw.chat([{"role": "user", "content": "test"}], [])
    assert exc.value.retryable is retryable
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_native_provider_sends_json_schema_only_when_requested(native_provider):
    raw, responses, requests = native_provider
    responses.extend([_completion(), _completion()])
    schema = {"type": "object", "properties": {"value": {"type": "string"}},
              "required": ["value"], "additionalProperties": False}
    messages = [{"role": "user", "content": "test"}]
    await raw.chat(messages, [], response_schema=schema)
    assert requests[0]["response_format"]["json_schema"]["schema"] == schema
    await raw.chat(messages, [])
    assert "response_format" not in requests[1]


@pytest.mark.asyncio
async def test_native_provider_passes_images_as_openai_content(native_provider):
    from cli_agent.models.image_input import ImageAttachment, normalize_images, user_message

    raw, responses, requests = native_provider
    responses.append(_completion())
    images = normalize_images([ImageAttachment("image/png", b"\x89PNG\r\n\x1a\nsynthetic")])
    message = user_message("Inspect", images)
    await raw.chat([message], [])
    content = requests[0]["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "Inspect"}
    assert content[1]["image_url"]["url"] == "data:image/png;base64," + images[0]["data"]
    assert "images" not in requests[0]["messages"][0]
    assert message["images"] == images


@pytest.mark.asyncio
async def test_native_provider_rejects_missing_completion_message(native_provider):
    from cli_agent.models.model import ModelRequestError

    raw, responses, requests = native_provider
    invalid = _completion()
    invalid["choices"] = []
    responses.append(invalid)
    with pytest.raises(ModelRequestError):
        await raw.chat([{"role": "user", "content": "test"}], [])
    assert len(requests) == 1
    assert raw.usage_history == []


@pytest.mark.asyncio
async def test_live_ollama_chat_opt_in():
    """Opt-in smoke test; requires an already installed local model, never pulls one."""
    import os
    from cli_agent.native.provider import NativeOllamaClient

    model = os.getenv("CLI_AGENT_TEST_OLLAMA_MODEL")
    if not model:
        pytest.skip("Set CLI_AGENT_TEST_OLLAMA_MODEL to an existing local Ollama model.")
    client = create_model_client(ModelConfig(provider="ollama", model=model, timeout=120))
    assert isinstance(client, NativeOllamaClient)
    answer = await client.chat([{"role": "user", "content": "Reply briefly with the word hello."}], [])
    assert answer["content"].strip()
    assert client.last_usage is not None and client.last_usage.input_tokens > 0
