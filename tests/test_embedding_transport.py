"""Network-profile regressions at the actual streaming HTTPX boundary."""
import asyncio

import httpx
import pytest

from cli_agent.context import knowledge_vector as vector
from cli_agent.security.network_policy import NetworkConfig
from cli_agent.settings.config import VectorKnowledgeConfig


class ObservedStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, hang=False):
        self.chunks = chunks
        self.hang = hang
        self.read_count = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk
        if self.hang:
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


def configure(monkeypatch, stream, *, headers=None, status=200, provider="ollama"):
    real_client = httpx.AsyncClient
    def respond(request):
        assert request.method == "POST"
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(status, headers=headers, stream=stream)
    def client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(respond), **kwargs)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    return vector.EmbeddingProvider(
        VectorKnowledgeConfig(provider=provider, model="test", base_url="http://localhost:11434"),
        NetworkConfig(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["ollama", "openai"])
@pytest.mark.parametrize("headers", [{}, {"content-length": "11"}])
async def test_embedding_counts_actual_bytes_before_json(monkeypatch, provider, headers):
    monkeypatch.setattr(vector, "MAX_EMBEDDING_RESPONSE_BYTES", 16)
    stream = ObservedStream([b"not JSON!", b"0123456789", b"never read"])
    embedder = configure(monkeypatch, stream, provider=provider, headers=headers)
    with pytest.raises(RuntimeError, match="byte limit"):
        await embedder.embed(["query"])
    assert stream.read_count == 2  # do not parse or read the rest
    assert stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("headers, message", [
    ({"content-length": "17"}, "byte limit"),
    ({"content-encoding": "gzip"}, "Compressed"),
    ({"content-length": "-1"}, "Invalid embedding response length"),
])
async def test_embedding_rejects_unsafe_headers_before_read(monkeypatch, headers, message):
    monkeypatch.setattr(vector, "MAX_EMBEDDING_RESPONSE_BYTES", 16)
    stream = ObservedStream([b"ignored"])
    embedder = configure(monkeypatch, stream, headers=headers)
    with pytest.raises(RuntimeError, match=message):
        await embedder.embed(["query"])
    assert stream.read_count == 0
    assert stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 401, 429, 500])
@pytest.mark.parametrize("headers", [{}, {"content-length": "1000000000"}])
async def test_embedding_unsuccessful_response_never_buffers_body(monkeypatch, status, headers):
    stream = ObservedStream([b"ignored"])
    embedder = configure(monkeypatch, stream, status=status, headers=headers)
    with pytest.raises(httpx.HTTPStatusError) as failure:
        await embedder.embed(["query"])
    assert failure.value.response.status_code == status
    assert stream.read_count == 0
    assert stream.closed


@pytest.mark.asyncio
async def test_embedding_absolute_deadline_closes_stream(monkeypatch):
    monkeypatch.setattr(vector, "EMBEDDING_TIMEOUT_SECONDS", 0.25)
    # Isolate scheduling timeout from machine-specific CA loading duration.
    context = vector.create_tls_context()
    monkeypatch.setattr(vector, "create_tls_context", lambda *args: context)
    stream = ObservedStream([b"{"], hang=True)
    embedder = configure(monkeypatch, stream)
    with pytest.raises(TimeoutError):
        await embedder.embed(["query"])
    assert stream.read_count == 1
    assert stream.closed


@pytest.mark.asyncio
async def test_embedding_accepts_valid_body_exactly_at_limit(monkeypatch):
    body = b'{"embeddings":[[1.0,2.0]]}'
    monkeypatch.setattr(vector, "MAX_EMBEDDING_RESPONSE_BYTES", len(body))
    stream = ObservedStream([body[:5], body[5:]])
    embedder = configure(monkeypatch, stream, headers={"content-length": str(len(body))})
    assert await embedder.embed(["query"]) == [[1.0, 2.0]]
    assert stream.closed
