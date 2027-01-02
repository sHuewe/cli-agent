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
repository = "docs"
""")


def select_fact(req):
    assert contains(req, FACT)
    # Choose only the actually received read result.
    return calls(call("final_result", {"source_refs": ["K2"], "coverage": "complete", "summary": "Found fact"}))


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
        assert "final_result" in offered(req)
        # A mixed output/effect batch cannot finalize a guessed selection,
        # even if the requested source will subsequently receive that ID.
        return calls(call("final_result", {"source_refs": ["K1"], "coverage": "complete"}),
                     call("docs__knowledge_index", {}))
    def invalid(req):
        assert contains(req, "K1")
        return calls(call("final_result", {"source_refs": ["K99"]}))
    def correct(req):
        assert contains(req, "K1")
        assert any(m["role"] == "tool" and "only these issued source_refs" in m["content"]
                   for m in req["messages"])
        return calls(call("final_result", {"source_refs": ["K1"]}))
    contract.provider.script(index, invalid, correct, "answer")
    async with contract.builder().build() as agent:
        assert (await agent.ask("Find index")).answer == "answer"


@pytest.mark.parametrize("backend", ["chromadb", "lancedb"])
@pytest.mark.parametrize("native_export", [False, True])
async def test_named_vector_sources_search_existing_data(contract, backend, native_export):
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
        return calls(call("final_result", {"source_refs": ["K1"], "coverage": "complete"}))

    def main(req):
        assert contains(req, FACT)
        assert "docs__knowledge_search" not in offered(req)
        return "grounded answer"

    if native_export:
        from cli_agent.sdk.phases import KnowledgeDependencies, KnowledgeOutput

        contract.provider.script(search, embed, select)
        async with contract.builder().build() as agent:
            deps = KnowledgeDependencies()
            result = await agent.get_knowledge_agent().run("Find fact", deps=deps)
            assert result.output == KnowledgeOutput(source_refs=["K1"], coverage="complete")
            assert deps.known_source_refs == {"K1"}
            assert FACT in str(deps.retrieved["content"])
            assert "fixture.pdf" in str(deps.retrieved["content"])
    else:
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
        assert offered(req) == {REENTRY, "final_result"}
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
        assert offered(req) == {REENTRY, "final_result"}
        return calls(call("final_result", {"plan": None}))

    def main(req):
        assert contains(req, FACT)
        assert "os__write_file" in offered(req)
        assert "docs__knowledge_read" not in offered(req)
        return "planned answer"

    contract.provider.script(planning, search, read, select_fact, plan, main)
    async with contract.builder(workspace_access="write").build() as agent:
        assert (await agent.ask("Find prerequisite")).answer == "planned answer"


async def test_session_bound_knowledge_agent_uses_shared_selection_contract(contract):
    from cli_agent.sdk.phases import KnowledgeDependencies
    setup_sources(contract, selection='["docs"]')

    def index(req):
        return calls(call("docs__knowledge_index", {}))

    def finish(req):
        output_name = next(name for name in offered(req) if name.startswith("final_result"))
        return calls(call(output_name, {
            "source_refs": ["K1"], "coverage": "complete", "summary": "Advisory index assessment",
        }))

    contract.provider.script(index, finish)
    async with contract.builder().build() as agent:
        deps = KnowledgeDependencies()
        result = await agent.get_knowledge_agent().run("Retrieve index", deps=deps)
        assert result.output.source_refs == ["K1"]
        assert deps.retrieved["content"][0]["source_ref"] == "K1"
        assert deps.known_source_refs == {"K1"}
        assert deps.retrieved["summary"] == result.output.summary == "Advisory index assessment"
        assert deps.retrieved["found_content"] is True
        assert deps.retrieved["reason_code"] == "selected"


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
        return calls(call("final_result", {"source_refs": ["K1"] if selected else [],
                           "summary": "UNSUPPORTED-ASSESSMENT", "coverage": "partial"}))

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

    contract.provider.script(calls(call("final_result", {"source_refs": []})),
                             request_more, search, assess, main)
    async with contract.builder().build() as agent:
        assert (await agent.ask("Find a fact")).answer == "answer"


@pytest.mark.parametrize("entrypoint", ["one-shot", "interactive", "api", "web-ui"])
async def test_named_knowledge_is_forwarded_by_all_entrypoints(contract, monkeypatch, capsys, entrypoint):
    """Exercise the actual constructors and a Main -> Knowledge reentry on each surface."""
    from uuid import uuid4

    import httpx

    from cli_agent.interfaces import agent_api, cli

    setup_sources(contract, selection='["docs"]')

    def index(req):
        assert "docs__knowledge_index" in offered(req)
        assert REENTRY not in offered(req)
        return calls(call("docs__knowledge_index", {"path": "."}))

    def read(req):
        assert "docs__knowledge_read" in offered(req)
        assert REENTRY not in offered(req)
        return calls(call("docs__knowledge_read", {"path": "fact.md"}))

    def request_more(req):
        assert contains(req, FACT)
        assert REENTRY in offered(req)
        assert "docs__knowledge_read" not in offered(req)
        return calls(call(REENTRY, {"question": "Check the actual recorded fact"}))

    def select_again(req):
        assert contains(req, FACT)
        return calls(call("final_result", {"source_refs": ["K1"], "coverage": "complete"}))

    def finish(req):
        assert contains(req, FACT)
        assert "docs__knowledge_read" not in offered(req)
        return "grounded entrypoint answer"

    contract.provider.script(index, read, select_fact, request_more, read, select_again, finish)
    launch_args = ["--config", str(contract.config), "--workspace", str(contract.workspace)]

    async def run_agui(app, origin, headers, *, browser=False):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            if browser:
                bootstrap = await client.post("/ui/bootstrap", headers=headers, json={})
                assert bootstrap.status_code == 200
                session = bootstrap.json()
                thread = session["session_id"]
                headers = {**headers, "x-cli-agent-lease": session["lease"]}
            else:
                thread = uuid4().hex
            response = await client.post("/ag-ui", headers={**headers, "Accept": "text/event-stream"},
                                         json={"threadId": thread, "runId": uuid4().hex,
                                               "protocolVersion": "1.0", "messages": [
                                                   {"id": "request-1", "role": "user", "content": "Find the fact"}
                                               ]})
            assert response.status_code == 200, response.text
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            assert events[-1]["type"] == "RUN_FINISHED"
            assert events[-1]["outcome"] == {"type": "success"}
            answer = "".join(e.get("delta", "") for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
            assert answer == "grounded entrypoint answer"

    if entrypoint == "one-shot":
        await cli.run(cli.build_parser().parse_args([*launch_args, "Find the fact"]))
        assert "grounded entrypoint answer" in capsys.readouterr().out
    elif entrypoint == "interactive":
        inputs = iter(["Find the fact", "quit"])
        monkeypatch.setattr("builtins.input", lambda *_args: next(inputs))
        await cli.run(cli.build_parser().parse_args(launch_args))
        assert "grounded entrypoint answer" in capsys.readouterr().out
    elif entrypoint == "api":
        service = agent_api.build_service(agent_api.build_parser().parse_args(launch_args))
        try:
            await run_agui(agent_api.create_app(service), "http://127.0.0.1",
                           {"Authorization": f"Bearer {service.token}"})
        finally:
            await service.shutdown()
    else:
        import uvicorn

        # Use the actual browser factory, session registry, authentication and
        # AG-UI route; replace only Uvicorn's socket-serving loop to drive ASGI.
        real_create_app = agent_api.create_app
        browser_state = {}

        def capture_app(service, *, ui):
            browser_state.update(ui)
            return real_create_app(service, ui=ui)

        async def serve(self, *, sockets):
            assert sockets[0].getsockname()[0] == "127.0.0.1"
            origin = browser_state["origin"]
            await run_agui(self.config.app, origin, {
                "Authorization": f"Bearer {browser_state['token']}",
                "Origin": origin, "x-cli-agent-browser": "1",
            }, browser=True)

        monkeypatch.setattr(agent_api, "create_app", capture_app)
        monkeypatch.setattr(uvicorn.Server, "serve", serve)
        await cli.run(cli.build_parser().parse_args([*launch_args, "--with-web-ui"]))
