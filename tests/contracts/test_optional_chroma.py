"""Public SDK Knowledge contracts with real persistent Chroma and HTTP embeddings."""
from __future__ import annotations

import json
import re

import pytest

from .harness import call, calls, contains, offered

FACT = "VERIFIED-CHROMA-FACT-913"
QUERY = "Find the recorded contract fact"


@pytest.mark.parametrize("native_export", [False, True])
async def test_real_chroma_selection_and_provenance(contract, native_export):
    chromadb = pytest.importorskip("chromadb")
    database = contract.root / "chroma"
    endpoint = contract.provider.url.removesuffix("/v1")
    collection = chromadb.PersistentClient(path=str(database)).create_collection(
        "knowledge", embedding_function=None,
        metadata={
            "cli_agent_embedding_provider": "ollama",
            "cli_agent_embedding_model": "contract-embedding",
            "cli_agent_embedding_endpoint": endpoint,
        },
    )
    collection.add(ids=["contract-record"], embeddings=[[1.0, 0.0]],
                   documents=[FACT], metadatas=[{"source": "fixture.pdf", "page": 7}])
    contract.project(extra=f'''
[knowledge]
mcp_servers = ["vector"]
[[mcp_servers]]
name = "vector"
builtin = "chromadb"
[mcp_servers.config]
database = {json.dumps(str(database))}
collection = "knowledge"
[mcp_servers.config.embedding]
provider = "ollama"
model = "contract-embedding"
base_url = {json.dumps(endpoint)}
''')

    def search(req):
        return calls(call("vector__knowledge_search", {"query": QUERY}))

    def embed(req):
        assert req == {"model": "contract-embedding", "input": [QUERY]}
        return {"embeddings": [[1.0, 0.0]]}

    def select(req):
        assert "vector__knowledge_search" in offered(req)
        assert not {"os__read_text_file", "os__read_file", "os__list_files", "os__write_file", "os__edit_file", "os__make_directory", "os__search_text", "os__find_files", "os__file_info", "os__delete_file", "os__copy_file", "os__move_file", "os__analyze_image"} & offered(req)
        assert contains(req, "fixture.pdf")
        assert contains(req, FACT)
        messages = "\n".join(str(m.get("content") or "") for m in req["messages"]
                             if m.get("role") != "system")
        token = re.search(r"\bK1\b", messages)
        assert token
        return json.dumps({"found_content": True, "selected_okf_tokens": [token.group()],
                           "warnings": [], "coverage": "complete", "covered_aspects": [],
                           "open_questions": []})

    def main(req):
        assert contains(req, FACT)
        assert contains(req, "fixture.pdf")
        assert "vector__knowledge_search" not in offered(req)
        return "grounded answer"

    if native_export:
        from cli_agent.sdk.phases import KnowledgeDependencies
        def native_select(req):
            value = json.loads(select(req))
            output_name = next(name for name in offered(req) if name.startswith("final_result"))
            return calls(call(output_name, value))
        contract.provider.script(search, embed, native_select)
        async with contract.builder().build() as agent:
            deps = KnowledgeDependencies()
            result = await agent.get_knowledge_agent().run(QUERY, deps=deps)
            assert result.output.found_content
            assert FACT in str(deps.retrieved)
            assert "fixture.pdf" in str(deps.retrieved)
    else:
        contract.provider.script(search, embed, select, main)
        async with contract.builder().with_knowledge_trace(include_content=True).build() as agent:
            result = await agent.ask(QUERY)
        assert result.answer == "grounded answer"
        assert any(FACT in (hit.content or "") for hit in result.knowledge_trace.selected)
        assert any(event.phase == "knowledge" for event in result.events)
    assert collection.count() == 1
    unchanged = collection.get(ids=["contract-record"])
    assert unchanged["documents"] == [FACT]
    assert unchanged["metadatas"] == [{"source": "fixture.pdf", "page": 7}]


@pytest.mark.parametrize("selected", [True, False])
async def test_missing_chroma_never_creates_index(contract, selected):
    database = contract.root / "missing-chroma"
    selection = '[knowledge]\nmcp_servers = ["vector"]\n' if selected else ''
    contract.project(extra=selection + f'''
[[mcp_servers]]
name = "vector"
builtin = "chromadb"
[mcp_servers.config]
database = {json.dumps(str(database))}
collection = "knowledge"
[mcp_servers.config.embedding]
provider = "ollama"
model = "contract-embedding"
base_url = {json.dumps(contract.provider.url.removesuffix("/v1"))}
''')
    if selected:
        with pytest.raises(FileNotFoundError, match="Chroma database directory not found"):
            async with contract.builder().build():
                pytest.fail("Missing selected index must not initialize")
        assert not contract.provider.requests
    else:
        contract.provider.script("without knowledge")
        async with contract.builder().build() as agent:
            assert (await agent.ask(QUERY)).answer == "without knowledge"
    assert not database.exists()
