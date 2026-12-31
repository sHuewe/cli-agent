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
    class Requests(list):
        headers = None

    requests = Requests()
    requests.headers = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            requests.headers.append(dict((k.lower(), v) for k, v in self.headers.items()))
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            response = responses.pop(0)
            if isinstance(response, tuple):
                status, payload, *extra = response
                headers = extra[0] if extra else {}
            else:
                status, payload, headers = 200, response, {}
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            for name, value in {
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
                **headers,
            }.items():
                if value is not None:
                    self.send_header(name, str(value))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                # The guarded client may close oversized/encoded responses
                # as soon as the response headers are received.
                pass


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


@pytest.mark.asyncio
async def test_native_provider_rejects_ambient_custom_headers(native_provider, monkeypatch):
    raw, responses, requests = native_provider
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "\n".join((
        "Authorization: Bearer synthetic-ambient", "Cookie: synthetic-ambient-cookie",
        "X-Api-Key: synthetic-ambient-key", "Host: synthetic-ambient.invalid",
        "X-Forwarded-Host: synthetic-ambient.invalid", "X-Custom: synthetic-ambient-custom",
        "content-type: multipart/form-data", "Content-Length: 1",
    )))
    raw.api_key = "synthetic-configured-key"
    raw.headers = {"X-Custom": "configured-value"}
    responses.extend([_completion(), _completion()])
    assert (await raw.chat([{"role": "user", "content": "test"}], []))["content"] == "done"
    sent = requests.headers[0]
    assert sent["authorization"] == "Bearer synthetic-configured-key"
    assert sent["x-custom"] == "configured-value"
    assert sent["host"] == raw.base_url.split("/")[2]
    assert "synthetic-ambient" not in json.dumps(sent)
    raw.api_key = None
    await raw.chat([{"role": "user", "content": "second"}], [])
    assert "authorization" not in requests.headers[1]
    assert "synthetic-ambient" not in json.dumps(requests.headers[1])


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
    from cli_agent.native.provider import OpenAIError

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
    from cli_agent.native.provider import OpenAIError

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


@pytest.mark.asyncio
async def test_native_tool_wire_protocol_preserves_original_calls_and_strips_internal_fields(native_provider):
    raw, responses, requests = native_provider
    reply = _completion()
    reply["choices"][0]["finish_reason"] = "tool_calls"
    reply["choices"][0]["message"] = {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "call-1", "type": "function",
                        "function": {"name": "search", "arguments": '{"q":"x"}'}}],
    }
    responses.extend([reply, _completion()])
    raw.api_key = "synthetic-explicit-key"
    raw.headers = {"X-Custom": "value"}
    tools = [{"type": "function", "function": {
        "name": "search", "description": "Search", "parameters": {
            "type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"],
        }}}]
    messages = [{"role": "user", "content": "hello", "thinking": "private-internal"}]
    result = await raw.chat(messages, tools)
    assert requests[0]["tools"][0]["function"]["name"] == "search"
    assert requests.headers[0]["authorization"] == "Bearer synthetic-explicit-key"
    assert requests.headers[0]["x-custom"] == "value"
    assert "thinking" not in requests[0]["messages"][0]
    call = result["tool_calls"][0]
    assert call["id"] == "call-1" and call["function"]["name"] == "search"
    args = call["function"]["arguments"]
    assert (json.loads(args) if isinstance(args, str) else args) == {"q": "x"}
    assert messages == [{"role": "user", "content": "hello", "thinking": "private-internal"}]
    raw.headers = {"Authorization": "Custom synthetic"}
    await raw.chat(messages + [result, {"role": "tool", "tool_call_id": "call-1", "content": "found"}], [])
    assert not requests[1].get("tools")
    assert requests.headers[1]["authorization"] == "Custom synthetic"
    assert requests[1]["messages"][1]["tool_calls"][0]["id"] == "call-1"
    assert json.loads(requests[1]["messages"][1]["tool_calls"][0]["function"]["arguments"]) == {"q": "x"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [408, 429, 500, 504, 524])
async def test_native_transient_http_error_retries_only_request(native_provider, status):
    from cli_agent.models.model import ModelRetryPolicy, RetryingModelClient, TokenUsage

    raw, responses, requests = native_provider
    responses.extend([(status, {"error": {"message": "synthetic"}}), _completion()])
    client = RetryingModelClient(raw, ModelRetryPolicy(max_attempts=2, initial_delay_seconds=0, max_delay_seconds=0))
    messages = [{"role": "user", "content": "test"}]
    assert (await client.chat(messages, []))["content"] == "done"
    assert len(requests) == 2 and requests[0] == requests[1]
    assert raw.usage_history == [TokenUsage(2, 1, 3)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 400])
async def test_configured_retry_policy_applies_to_native_requests(native_provider, tmp_path, status):
    from cli_agent.models.model import RetryingModelClient, TokenUsage
    from cli_agent.native.provider import NativeOllamaClient, OpenAIError, native_messages, product_response
    from cli_agent.settings.config import load_config
    from pydantic_ai.models import ModelRequestParameters

    raw, responses, requests = native_provider
    provider = "ollama" if isinstance(raw, NativeOllamaClient) else "openai"
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f'[model]\nprovider = "{provider}"\nmodel = "contract"\nbase_url = "{raw.base_url}"\n'
        '[model.retry]\nmax_attempts = 2\ninitial_delay_seconds = 0\n',
        encoding="utf-8",
    )
    client = create_model_client(load_config(config_file).model)
    assert isinstance(client, RetryingModelClient)
    responses.extend([(status, {"error": {"message": "synthetic"}}), _completion()])
    messages = native_messages([{"role": "user", "content": "test"}])
    params = ModelRequestParameters(output_mode="text")
    if status == 500:
        result = await client.request_native(messages, None, params)
        assert product_response(result)["content"] == "done"
        assert len(requests) == 2 and requests[0] == requests[1]
        assert client.usage_history == [TokenUsage(2, 1, 3)]
    else:
        with pytest.raises(OpenAIError, match="HTTP 400"):
            await client.request_native(messages, None, params)
        assert len(requests) == 1


@pytest.mark.asyncio
async def test_native_http_error_does_not_expose_provider_body(native_provider):
    from cli_agent.native.provider import OpenAIError

    raw, responses, requests = native_provider
    responses.append((400, {"error": {"message": "SYNTHETIC_PRIVATE_INPUT\x00"}}))
    with pytest.raises(OpenAIError, match="HTTP 400") as exc:
        await raw.chat([{"role": "user", "content": "test"}], [])
    assert not exc.value.retryable
    assert "SYNTHETIC_PRIVATE_INPUT" not in str(exc.value)
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
    {"Content-Length": "9999999"},
    {"Content-Length": None},
    {"Content-Encoding": "gzip"},
])
async def test_native_response_limits_are_enforced_on_wire(native_provider, headers):
    from cli_agent.native.provider import OpenAIError

    raw, responses, requests = native_provider
    raw.max_response_bytes = 128
    responses.append((200, _completion(), headers))
    with pytest.raises(OpenAIError, match="byte limit|compressed") as exc:
        await raw.chat([{"role": "user", "content": "test"}], [])
    assert not exc.value.retryable
    assert not raw.usage_history
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_native_response_exact_limit_and_bounded_error_body(native_provider, monkeypatch):
    from cli_agent.native.provider import OpenAIError

    raw, responses, requests = native_provider
    body = json.dumps(_completion()).encode()
    raw.max_response_bytes = len(body)
    responses.append((200, body))
    assert (await raw.chat([{"role": "user", "content": "test"}], []))["content"] == "done"
    monkeypatch.setattr("cli_agent.native.provider.MAX_MODEL_ERROR_BODY_BYTES", 32)
    responses.append((500, b"x" * 100, {"Content-Length": None}))
    with pytest.raises(OpenAIError, match="byte limit") as exc:
        await raw.chat([{"role": "user", "content": "test"}], [])
    assert not exc.value.retryable
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_legacy_vision_environment_uses_shared_guarded_provider(native_provider, tmp_path, monkeypatch):
    from cli_agent.platform import vision_analysis
    from cli_agent.platform.os_operations import Workspace
    from cli_agent.native.provider import NativeOpenAIClient
    from cli_agent.settings.config import McpServerConfig
    from cli_agent.security.network_policy import NetworkConfig
    from cli_agent.settings.admin_config import AdminConfig
    import base64

    raw, responses, requests = native_provider
    responses.append(_completion())
    monkeypatch.delenv("CLI_AGENT_VISION_CONFIG", raising=False)
    monkeypatch.setenv("VISION_MODEL", "vision")
    monkeypatch.setenv("VISION_BASE_URL", raw.base_url)
    monkeypatch.setenv("VISION_TIMEOUT", "450")
    monkeypatch.setenv("VISION_API_KEY_ENV", "VISION_CLEANUP_TEST_KEY")
    monkeypatch.setenv("VISION_CLEANUP_TEST_KEY", "synthetic-vision-key")
    monkeypatch.setattr(vision_analysis, "load_admin_config",
                        lambda: AdminConfig(network=NetworkConfig(model_allowed_hosts=("127.0.0.1",))))
    vision = vision_analysis.vision_config_from_environment()
    assert isinstance(vision.client, NativeOpenAIClient)
    assert vision.client.timeout == 450
    assert vision.client.max_response_bytes == vision_analysis.MAX_RESPONSE_BYTES
    png = b"\x89PNG\r\n\x1a\n" + b"synthetic-image"
    (tmp_path / "image.png").write_bytes(png)
    workspace = Workspace.from_directory(tmp_path, McpServerConfig(name="os"))
    assert await vision_analysis.analyze_image(workspace, "image.png", "Which error?", vision, context="Details") == "done"
    content = requests[0]["messages"][0]["content"]
    assert content[0]["text"].startswith("Which error?")
    assert "Details" in content[0]["text"]
    assert content[1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(png).decode()
    assert not requests[0].get("tools")
    assert requests.headers[0]["authorization"] == "Bearer synthetic-vision-key"
    assert requests.headers[0]["accept-encoding"] == "identity"


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    (429, {"error": {"message": "PRIVATE_DETAILS"}}),
    (401, {"error": {"message": "PRIVATE_DETAILS"}}),
    (503, {"error": {"message": "PRIVATE_DETAILS"}}),
    (400, {"error": {"message": "PRIVATE_DETAILS"}}),
    (200, b"not-json PRIVATE_DETAILS"),
    {"choices": []},
    {"choices": [{"message": {}}]},
    {"choices": [{"message": {"content": None}}]},
])
async def test_native_vision_errors_are_safe(native_provider, tmp_path, response):
    from cli_agent.platform import vision_analysis
    from cli_agent.platform.os_operations import Workspace, WorkspaceError
    from cli_agent.settings.config import McpServerConfig

    raw, responses, requests = native_provider
    responses.append(response)
    (tmp_path / "image.png").write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
    workspace = Workspace.from_directory(tmp_path, McpServerConfig(name="os"))
    vision = vision_analysis.VisionConfig(raw)
    with pytest.raises(WorkspaceError) as exc:
        await vision_analysis.analyze_image(workspace, "image.png", "Question", vision)
    assert "PRIVATE_DETAILS" not in str(exc.value)
    assert len(requests) == 1


def test_native_tool_projection_cannot_mutate_policy_schema():
    from cli_agent.native.provider import native_tool_definition

    tool = {"type": "function", "function": {"name": "read_file",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}
    definition = native_tool_definition(tool, sequential=True)
    assert definition.name == "read_file" and definition.sequential
    definition.parameters_json_schema["properties"].clear()
    assert tool["function"]["parameters"]["properties"] == {"path": {"type": "string"}}
    # A missing schema is not silently projected as a permissive one.
    with pytest.raises(KeyError):
        native_tool_definition({"function": {"name": "read_file"}})
    # The internal graph preserves schema-free injected ModelClient catalogs;
    # the real wire provider still requires a schema before making a request.
    assert native_tool_definition({"function": {"name": "read_file"}}, require_schema=False).parameters_json_schema == {}


@pytest.mark.asyncio
async def test_native_malformed_tool_args_remain_available_for_policy_rejection(native_provider):
    raw, responses, requests = native_provider
    reply = _completion()
    reply["choices"][0]["finish_reason"] = "tool_calls"
    reply["choices"][0]["message"] = {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "bad-1", "type": "function",
                        "function": {"name": "search", "arguments": "not-json"}}],
    }
    responses.append(reply)
    tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]
    result = await raw.chat([{"role": "user", "content": "test"}], tools)
    assert result["tool_calls"][0]["function"]["arguments"] == "not-json"
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_native_connection_error_is_retryable_and_vision_safe(native_provider, monkeypatch, tmp_path):
    import httpx2
    from cli_agent.native.provider import _BoundedTransport, OpenAIError
    from cli_agent.platform import vision_analysis
    from cli_agent.platform.os_operations import Workspace, WorkspaceError
    from cli_agent.settings.config import McpServerConfig

    async def offline(self, request):
        raise httpx2.ConnectError("PRIVATE_DETAILS", request=request)

    monkeypatch.setattr(_BoundedTransport, "handle_async_request", offline)
    raw, responses, requests = native_provider
    with pytest.raises(OpenAIError) as exc:
        await raw.chat([{"role": "user", "content": "test"}], [])
    assert exc.value.retryable
    assert "PRIVATE_DETAILS" not in str(exc.value)
    (tmp_path / "image.png").write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
    workspace = Workspace.from_directory(tmp_path, McpServerConfig(name="os"))
    with pytest.raises(WorkspaceError) as exc:
        await vision_analysis.analyze_image(workspace, "image.png", "Question", vision_analysis.VisionConfig(raw))
    assert "PRIVATE_DETAILS" not in str(exc.value)
    assert not raw.usage_history


def test_native_provider_fresh_process_has_only_explicit_transport(native_provider, tmp_path, monkeypatch):
    """From first application import through retries, errors and both Vision paths."""
    import os
    from pathlib import Path
    import subprocess
    import sys
    from urllib.parse import urlsplit
    from cli_agent.native.provider import NativeOllamaClient
    from contracts.harness import serve_provider

    raw, responses, requests = native_provider
    provider = "ollama" if isinstance(raw, NativeOllamaClient) else "openai"
    with serve_provider() as trap:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(name, trap.url)
        monkeypatch.setenv("NO_PROXY", "")
        for name in ("OPENAI_API_KEY", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "LOGFIRE_TOKEN"):
            monkeypatch.setenv(name, "SYNTHETIC-AMBIENT-MARKER")
        monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Api-Key: SYNTHETIC-AMBIENT-MARKER\nAuthorization: Bearer SYNTHETIC-AMBIENT-MARKER")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", trap.url)
        monkeypatch.delenv("PYDANTIC_AI_NO_VERSION_CHECK", raising=False)
        responses.extend([
            (503, {"error": {"message": "synthetic failure"}}, {}), _completion(),
            (307, {}, {"Location": trap.url + "/chat/completions"}),
            (200, b"x" * 2048, {"Content-Length": None}),
            _completion(), _completion(), _completion(),
        ])
        result = subprocess.run(
            [sys.executable, str(Path(__file__).parent / "contracts" / "native_process_probe.py"),
             provider, raw.base_url, str(tmp_path)],
            env=os.environ.copy(), capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        observation = json.loads(result.stdout.splitlines()[-1])
        assert observation["unexpected"] == []
        allowed = urlsplit(raw.base_url)
        assert observation["connections"] and all(
            conn == [allowed.hostname, allowed.port] for conn in observation["connections"]
        )
        assert not trap.requests and not trap.failures
    assert not responses
    assert len(requests) == 7
    assert requests[0] == requests[1]
    for header in requests.headers:
        assert not {"authorization", "openai-organization", "openai-project"} & header.keys()
        assert "SYNTHETIC-AMBIENT-MARKER" not in json.dumps(header)
    assert "SYNTHETIC-AMBIENT-MARKER" not in result.stdout + result.stderr
    # Two distinct image paths, and no raw image retained in main phase.
    assert sum("data:image/png;base64," in json.dumps(req) for req in requests) == 2
