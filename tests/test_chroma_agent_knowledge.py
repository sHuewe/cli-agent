"""Integration contracts for the externally managed Chroma Knowledge backend."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from cli_agent.settings.config import VectorKnowledgeConfig, load_config
from cli_agent.context.chroma_knowledge import ChromaKnowledgeSession


def _config(**overrides) -> VectorKnowledgeConfig:
    return VectorKnowledgeConfig(mode="chroma", database="chroma-dir", **overrides)


def test_chroma_configuration_does_not_require_okf(tmp_path):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[knowledge.vector]\nbackend = "chroma"\n'
        'database = "./chroma-db"\ncollection = "reports"\n'
        'provider = "ollama"\nmodel = "embeddinggemma"\n'
        'search_limit = 3\nrequired = false\n',
        encoding="utf-8",
    )
    loaded = load_config(config_file)
    assert loaded.okf is None
    assert loaded.knowledge_vector is not None
    assert loaded.knowledge_vector.mode == "chroma"
    assert loaded.knowledge_vector.collection == "reports"
    assert loaded.knowledge_vector.search_limit == 3
    assert loaded.knowledge_vector.required is False


@pytest.mark.parametrize("declaration", [
    'backend = "unknown"\n',
    'backend = "chroma"\nmode = "okf"\n',
    'backend = "chroma"\ncollection = ""\n',
    'backend = "chroma"\nmax_files = 3\n',
    'backend = "chroma"\nsearch_limit = 21\n',
    'backend = "sqlite"\ncollection = "docs"\n',
])
def test_invalid_chroma_config_fails_closed(tmp_path, declaration):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[knowledge.vector]\n' + declaration, encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(config_file)


class StubReader:
    def __init__(self, hits):
        self.hits = hits
        self.calls = []

    async def search(self, query, *, limit):
        self.calls.append((query, limit))
        return self.hits


def _hit(identifier="c-12", *, content="Die Authentifizierung erfolgt mittels OAuth2."):
    return SimpleNamespace(
        id=identifier, content=content, source="handbuch.pdf",
        metadata={"page": 17}, distance=0.23,
    )


@pytest.mark.asyncio
async def test_chroma_adapter_exposes_real_chunks_with_provenance():
    rag = StubReader([_hit()])
    session = ChromaKnowledgeSession(config=_config(search_limit=3), rag=rag)
    result = await session.search("OAuth2")
    assert rag.calls == [("OAuth2", 3)]
    assert result["entries"] == [{
        "id": "c-12", "content": "Die Authentifizierung erfolgt mittels OAuth2.",
        "source": "handbuch.pdf", "metadata": {"page": 17}, "distance": 0.23,
    }]
    tool_result = await session.call_tool("knowledge_search", {"query": "OAuth2"})
    assert not tool_result.isError
    assert tool_result.structuredContent["entries"][0]["source"] == "handbuch.pdf"
    assert (await session.call_tool("not_allowed", {"query": "OAuth2"})).isError


@pytest.mark.asyncio
async def test_chroma_adapter_rejects_oversized_untrusted_chunks():
    session = ChromaKnowledgeSession(config=_config(), rag=StubReader([
        _hit(content="x" * 16_001),
    ]))
    with pytest.raises(ValueError, match="maximum context size"):
        await session.search("what")

























def test_chroma_summary_never_includes_raw_result_data():
    from cli_agent.context.chroma_knowledge import chroma_search_event_summary

    result = {"query": "secret question", "entries": [{
        "id": "secret-id", "content": "sensitive document text",
        "source": "internal.pdf", "metadata": {"private": "value"},
    }]}
    assert chroma_search_event_summary(result, collection="knowledge", initial=False) == {
        "matches": 1, "collection": "knowledge", "initial": False,
    }
