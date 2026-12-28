"""Named Knowledge uses real local MCP sessions and ordinary phase boundaries."""
import json

import pytest

from .harness import call, calls, contains, offered

REENTRY = "knowledge_reentry__request_additional_knowledge"
FACT = "NAMED-OKF-FACT-152"


def setup_sources(contract, *, selection='["docs", "os"]'):
    repository = contract.root / "docs"
    repository.mkdir()
    (repository / "index.md").write_text("[Fact](fact.md)\n", encoding="utf-8")
    (repository / "fact.md").write_text(
        "---\ntype: concept\ntitle: Fact\n---\n" + FACT + "\n", encoding="utf-8")
    contract.project(extra=f"""
[knowledge]
mcp_servers = {selection}
[[mcp_servers]]
name = "docs"
builtin = "okf"
[mcp_servers.config]
repository = {json.dumps(str(repository))}
""")


def select_fact(req):
    assert contains(req, FACT)
    # Choose only the actually received read result.
    return json.dumps({"source_refs": ["K2"], "coverage": "complete", "summary": "Found fact"})


async def test_named_sources_are_scoped_and_handed_off(contract):
    setup_sources(contract)
    def index(req):
        assert "docs__knowledge_index" in offered(req)
        assert "os__read_text_file" in offered(req)
        assert "os__write_file" not in offered(req)
        assert REENTRY not in offered(req)
        return calls(call("docs__knowledge_index", {"path": "."}))

    def read(req):
        assert contains(req, "fact.md")
        return calls(call("docs__knowledge_read", {"path": "fact.md"}))

    def main(req):
        assert contains(req, FACT)
        assert "docs__knowledge_read" not in offered(req)
        assert "os__write_file" in offered(req)
        assert REENTRY in offered(req)
        return "answer"

    contract.provider.script(index, read, select_fact, main)
    async with contract.builder(workspace_access="write").with_knowledge_trace(include_content=True).build() as agent:
        result = await agent.ask("Find the fact")
    assert result.answer == "answer"
    assert any(FACT in (hit.content or "") for hit in result.knowledge_trace.selected)


async def test_ungranted_os_and_unselected_sources_do_not_start_knowledge(contract):
    setup_sources(contract, selection='["os"]')
    def main(req):
        assert REENTRY not in offered(req)
        assert not any(name.startswith(("os__", "docs__")) for name in offered(req))
        return "without knowledge"
    contract.provider.script(main)
    async with contract.builder().build() as agent:
        assert (await agent.ask("No tools")).answer == "without knowledge"


async def test_unknown_reference_requires_correction(contract):
    setup_sources(contract, selection='["docs"]')
    def index(req):
        return calls(call("docs__knowledge_index", {}))
    def invalid(req):
        return json.dumps({"source_refs": ["K99"]})
    def correct(req):
        assert contains(req, "K1")
        return json.dumps({"source_refs": ["K1"]})
    contract.provider.script(index, invalid, correct, "answer")
    async with contract.builder().build() as agent:
        assert (await agent.ask("Find index")).answer == "answer"


@pytest.mark.parametrize("backend", ["chromadb", "lancedb"])
async def test_named_vector_sources_search_existing_data(contract, backend):
    endpoint = contract.provider.url.removesuffix("/v1")
    database = contract.root / backend
    if backend == "chromadb":
        chromadb = pytest.importorskip("chromadb")
        collection = chromadb.PersistentClient(path=str(database)).create_collection(
            "knowledge", embedding_function=None,
            metadata={
                "cli_agent_embedding_provider": "ollama",
                "cli_agent_embedding_model": "contract-embedding",
                "cli_agent_embedding_endpoint": endpoint,
            },
        )
        collection.add(ids=["record"], embeddings=[[1.0, 0.0]], documents=[FACT],
                       metadatas=[{"source": "fixture.pdf"}])
        config = 'collection = "knowledge"'
    else:
        lancedb = pytest.importorskip("lancedb")
        import pyarrow as pa
        db = lancedb.connect(str(database))
        table = db.create_table("knowledge", data=[{
            "id": "record", "content": FACT, "vector": [1.0, 0.0], "source": "fixture.pdf",
        }], schema=pa.schema([
            pa.field("id", pa.string()), pa.field("content", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), 2)), pa.field("source", pa.string()),
        ]))
        config = 'table = "knowledge"\nsource_column = "source"'
    contract.project(extra=f'''
[knowledge]
mcp_servers = ["docs"]
[[mcp_servers]]
name = "docs"
builtin = "{backend}"
[mcp_servers.config]
database = {json.dumps(str(database))}
{config}
[mcp_servers.config.embedding]
provider = "ollama"
model = "contract-embedding"
base_url = {json.dumps(endpoint)}
''')
    def search(req):
        assert "docs__knowledge_search" in offered(req)
        assert not contains(req, FACT)
        return calls(call("docs__knowledge_search", {"query": "Find fact"}))

    def embed(req):
        assert req == {"model": "contract-embedding", "input": ["Find fact"]}
        return {"embeddings": [[1.0, 0.0]]}

    def select(req):
        assert contains(req, FACT)
        assert contains(req, "fixture.pdf")
        return json.dumps({"source_refs": ["K1"], "coverage": "complete"})

    def main(req):
        assert contains(req, FACT)
        assert "docs__knowledge_search" not in offered(req)
        return "grounded answer"

    contract.provider.script(search, embed, select, main)
    async with contract.builder().with_knowledge_trace(include_content=True).build() as agent:
        result = await agent.ask("Find fact")
    assert result.answer == "grounded answer"
    if backend == "chromadb":
        assert collection.count() == 1
        assert collection.get(ids=["record"])["documents"] == [FACT]
    else:
        assert table.count_rows() == 1
        assert table.to_arrow().to_pylist()[0]["content"] == FACT


async def test_planning_can_only_delegate_retrieval_to_knowledge(contract):
    setup_sources(contract)
    with contract.config.open("r+", encoding="utf-8") as file:
        config = file.read().replace("[agent]\n", "[agent]\nplanning_enabled = true\n")
        file.seek(0)
        file.write(config)
        file.truncate()

    def planning(req):
        assert offered(req) == {REENTRY}
        return calls(call(REENTRY, {"question": "Find the prerequisite fact"}))

    def search(req):
        assert "docs__knowledge_index" in offered(req)
        assert "os__read_text_file" in offered(req)
        assert REENTRY not in offered(req)
        return calls(call("docs__knowledge_index", {"path": "."}))

    def read(req):
        return calls(call("docs__knowledge_read", {"path": "fact.md"}))

    def plan(req):
        assert contains(req, FACT)
        assert offered(req) == {REENTRY}
        return json.dumps({"plan": None})

    def main(req):
        assert contains(req, FACT)
        assert "os__write_file" in offered(req)
        assert "docs__knowledge_read" not in offered(req)
        return "planned answer"

    contract.provider.script(planning, search, read, select_fact, plan, main)
    async with contract.builder(workspace_access="write").build() as agent:
        assert (await agent.ask("Find prerequisite")).answer == "planned answer"


async def test_session_bound_knowledge_agent_retains_sdk_contract(contract):
    from cli_agent.sdk.phases import KnowledgeDependencies
    setup_sources(contract, selection='["docs"]')

    def index(req):
        return calls(call("docs__knowledge_index", {}))

    def finish(req):
        output_name = next(name for name in offered(req) if name.startswith("final_result"))
        return calls(call(output_name, {
            "found_content": True, "selected_okf_tokens": ["K1"], "coverage": "complete",
        }))

    contract.provider.script(index, finish)
    async with contract.builder().build() as agent:
        deps = KnowledgeDependencies()
        result = await agent.get_knowledge_agent().run("Retrieve index", deps=deps)
        assert result.output.selected_okf_tokens == ["K1"]
        assert deps.retrieved["content"][0]["source_ref"] == "K1"


@pytest.mark.parametrize("selected", [False, True])
async def test_named_reentry_keeps_assessment_visible_without_granting_evidence_authority(contract, selected):
    setup_sources(contract, selection='["docs"]')

    def request_more(req):
        assert REENTRY in offered(req)
        return calls(call(REENTRY, {"question": "Retrieve the actual fact"}))

    def search(req):
        assert "docs__knowledge_read" in offered(req)
        return calls(call("docs__knowledge_read", {"path": "fact.md"}))

    def assess(req):
        assert contains(req, FACT)
        return json.dumps({"source_refs": ["K1"] if selected else [],
                           "summary": "UNSUPPORTED-ASSESSMENT", "coverage": "partial"})

    def main(req):
        # The real native evidence capability annotates the reentry return,
        # not the LLM's advisory selection result.
        visible_results = [json.loads(m["content"]) for m in req["messages"]
                           if m["role"] == "tool" and "UNSUPPORTED-ASSESSMENT" in m["content"]]
        assert len(visible_results) == 1
        result = visible_results[0]
        assert result["knowledge"]["summary"] == "UNSUPPORTED-ASSESSMENT"
        if selected:
            assert result["source_ref"].startswith("S")
            assert FACT in json.dumps(result["knowledge"]["content"])
        else:
            assert "source_ref" not in result
            assert not result["knowledge"]["content"]
        return "answer"

    contract.provider.script(json.dumps({"source_refs": []}),
                             request_more, search, assess, main)
    async with contract.builder().build() as agent:
        assert (await agent.ask("Find a fact")).answer == "answer"
