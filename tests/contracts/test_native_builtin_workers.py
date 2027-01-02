"""Managed file tools share the native registry but preserve the worker boundary."""
from .harness import call, calls, contains, offered
from .test_knowledge_and_delegation import setup_repository, read_concept, select_concept


async def test_managed_builtin_workers_use_discovered_native_mcp_sessions(contract, monkeypatch):
    from cli_agent.native.mcp import NativeMCPSession

    setup_repository(contract)
    (contract.workspace / "public.txt").write_text("PUBLIC-OS-RESULT", encoding="utf-8")
    (contract.workspace / "table.csv").write_text("name,count\nPRIVATE-RAW-DATASET,1\n", encoding="utf-8")
    invoked = []
    original = NativeMCPSession.call_tool

    async def record(self, name, arguments):
        result = await original(self, name, arguments)
        invoked.append(name)
        return result

    monkeypatch.setattr(NativeMCPSession, "call_tool", record)

    def main(req):
        assert {"os__read_text_file", "data__export_data"} <= offered(req)
        return calls(call("os__read_text_file", {"path": "public.txt"}),
                     call("data__export_data", {"path": "table.csv", "format": "csv"}))

    def verify(req):
        assert contains(req, "PUBLIC-OS-RESULT")
        assert contains(req, "workspace_path")
        assert not contains(req, "PRIVATE-RAW-DATASET")
        return "done"

    contract.provider.script(read_concept, select_concept, main, verify)
    async with contract.builder(workspace_access="read", with_data=True).build() as agent:
        result = await agent.ask("Read the concept, text and export the dataset")
    assert result.answer == "done"
    # OS and Data keep their isolated NativeMCPSession workers; named OKF
    # now uses the generic in-memory local MCP connection instead.
    assert {"read_text_file", "export_data"} <= set(invoked)
    assert "knowledge_index" not in invoked
    assert "knowledge_read" not in invoked


async def test_data_artifact_pipeline_without_os_access(contract, monkeypatch):
    import json
    from uuid import UUID, uuid4

    from cli_agent.security.mcp_result_artifacts import McpResultArtifacts
    from . import harness

    # The test previously searched for 1234/7654 anywhere in the wire
    # transcript, including random hexadecimal call IDs. Force that collision
    # and use distinctive data canaries instead of weakening the leak check.
    monkeypatch.setattr(harness, "uuid4", lambda: UUID(hex="12347654" + uuid4().hex[8:]))
    private_value = 870123456789012
    foreign_value = 880765432109876
    private_canary = "PRIVATE-WORKSPACE-ROW-CANARY"
    foreign_canary = "FOREIGN-SESSION-ROW-CANARY"

    contract.project(agent_options="evidence_validation_enabled = true")
    (contract.workspace / "private.json").write_text(
        json.dumps([{"v": private_value, "canary": private_canary}]), encoding="utf-8",
    )
    foreign = McpResultArtifacts(contract.workspace, ())
    foreign_path = foreign.save(
        json.dumps([{"v": foreign_value, "canary": foreign_canary}]), structured=True,
    )
    artifact_refs = []
    source_refs = []

    def last_tool(req):
        return json.loads([m["content"] for m in req["messages"] if m["role"] == "tool"][-1])

    def start(req):
        assert {"data__wrap_data", "data__analyze_intervals", "data__export_data", "agent__publish_artifact"} <= offered(req)
        assert not any(name.startswith("os__") for name in offered(req))
        return calls(call("data__wrap_data", {
            "content": '[{"t":"2026-01-01T00:00:00Z","v":2},{"t":"2026-01-01T00:00:03Z","v":5},{"t":"2026-01-01T00:00:08Z","v":0}]',
        }))

    def analyze(req):
        artifact = last_tool(req)
        artifact_refs.append(artifact["workspace_path"])
        source_refs.append(artifact["source_ref"])
        return calls(call("data__analyze_intervals", {
            "path": artifact["workspace_path"],
            "time_column": "t", "value_column": "v", "condition": "gt", "threshold": 0,
            "max_gap_seconds": 10,
        }))

    def export(req):
        artifact = last_tool(req)
        artifact_refs.append(artifact["workspace_path"])
        source_refs.append(artifact["source_ref"])
        assert artifact["summary"]["total_seconds"] == 8
        return calls(call("data__export_data", {
            "path": artifact["workspace_path"], "records_path": artifact["records_path"],
            "format": "csv",
        }))

    def evidence(req):
        artifact = last_tool(req)
        artifact_refs.append(artifact["workspace_path"])
        source_refs.append(artifact["source_ref"])
        return calls(call("agent__add_evidence", {
            "id": "duration", "type": "calculation", "statement": "Eight seconds above threshold",
            "source_refs": [source_refs[1]],
        }))

    def validate(req):
        assert not offered(req)
        payload = json.loads(req["messages"][-1]["content"])
        sources = payload["sources"]
        assert [s["source_ref"] for s in sources] == [source_refs[1], source_refs[0]]
        assert sources[0]["parent_source_refs"] == [source_refs[0]]
        assert sources[0]["lineage_complete"] is True
        assert sources[0]["operation_parameters"]["value_column"] == "v"
        assert sources[0]["operation_parameters"]["threshold"] == 0
        assert sources[1]["lineage_ancestor"] is True
        assert sources[0]["content_mode"] == sources[1]["content_mode"] == "metadata"
        assert not payload["source_expansion_available"]
        assert not any('"v":2' in s["content"] for s in sources)
        return json.dumps({"status": "supported", "reason": "source lineage verified"})

    def reuse_ancestor(req):
        assert contains(req, "supported")
        calls_in_context = [c["function"]["name"] for m in req["messages"] for c in m.get("tool_calls") or []]
        assert "data__wrap_data" in calls_in_context
        assert "data__analyze_intervals" in calls_in_context
        results = [json.loads(m["content"]) for m in req["messages"]
                   if m.get("role") == "tool"]
        retained = {item["source_ref"]: item for item in results if item.get("source_ref") in source_refs[:2]}
        assert set(retained) == set(source_refs[:2])
        for ref, path in zip(source_refs[:2], artifact_refs[:2]):
            assert retained[ref]["workspace_path"] == path
            assert retained[ref]["evidence_refs"] == ["E1"]
            assert not retained[ref].get("compacted")
        assert "data__export_data" in calls_in_context
        state_message = next(m["content"] for m in req["messages"]
                             if "[cli-agent evidence state:" in str(m.get("content", "")))
        state = json.loads(state_message.split("\n", 1)[1])
        assert state["source_artifacts"][source_refs[0]]["workspace_path"] == artifact_refs[0]
        return calls(call("data__preview_data", {"path": state["source_artifacts"][source_refs[0]]["workspace_path"],
                                                "records_path": "/rows"}))

    def publish(req):
        assert contains(req, "supported")
        assert "data__preview_data" in [c["function"]["name"] for m in req["messages"] for c in m.get("tool_calls") or []]
        return calls(call("agent__publish_artifact", {
            "path": artifact_refs[-1], "filename": "intervals.csv",
        }))

    def deny_workspace(req):
        return calls(call("data__preview_data", {"path": "private.json"}))

    def deny_foreign(req):
        assert contains(req, "call_12347654")
        assert not contains(req, str(private_value))
        assert not contains(req, private_canary)
        return calls(call("data__preview_data", {"path": foreign_path}))

    def verify(req):
        assert contains(req, "call_12347654")
        assert not contains(req, str(private_value))
        assert not contains(req, private_canary)
        assert not contains(req, str(foreign_value))
        assert not contains(req, foreign_canary)
        return "done"

    contract.provider.script(start, analyze, export, evidence, validate, reuse_ancestor, publish, deny_workspace, deny_foreign, verify)
    try:
        async with contract.builder(with_data=True).build() as agent:
            result = await agent.ask("Analyze and export the dataset")
            assert result.answer == "done"
            assert len(artifact_refs) == 3
            assert "integral_value_seconds" in (contract.workspace / artifact_refs[-1]).read_text()
            assert any(t.name == "agent__publish_artifact" and t.status == "success" for t in result.tool_calls)
            assert not any(t.name == "agent__get_source" for t in result.tool_calls)
            rejected = [t for t in result.tool_calls if t.name == "data__preview_data" and t.status == "error"]
            assert any(t.name == "data__preview_data" and t.status == "success" for t in result.tool_calls)
            assert len(rejected) == 2 and all(t.status == "error" for t in rejected)
        assert all(not (contract.workspace / ref).exists() for ref in artifact_refs)
        assert (contract.workspace / foreign_path).is_file()
    finally:
        foreign.cleanup()


async def test_managed_select_data_repairs_sort_shape_and_limits_artifact(contract):
    import json

    paths = []

    def last_tool(req):
        return [m["content"] for m in req["messages"] if m["role"] == "tool"][-1]

    def start(req):
        schema = next(t["function"]["parameters"] for t in req["tools"]
                      if t["function"]["name"] == "data__select_data")
        assert schema["properties"]["sort_by"]["type"] == "array"
        assert "anyOf" not in schema["properties"]["sort_by"]
        return calls(call("data__wrap_data", {
            "content": '[{"name":"a","value":2},{"name":"b","value":9},{"name":"c","value":7}]'
        }))

    def invalid(req):
        paths.append(json.loads(last_tool(req))["workspace_path"])
        return calls(call("data__select_data", {
            "path": paths[0], "sort_by": {"column": "value", "order": "asc"}, "limit": 2,
        }))

    def retry(req):
        assert "sort_by must be an array" in last_tool(req)
        return calls(call("data__select_data", {
            "path": paths[0], "sort_by": {"column": "value"}, "descending": True,
            "records_path": None, "limit": 2,
        }))

    def verify(req):
        meta = json.loads(last_tool(req))
        paths.append(meta["workspace_path"])
        assert meta["row_count"] == 2 and meta["summary"]["limit"] == 2
        assert [row["name"] for row in meta["sample_rows"]] == ["b", "c"]
        return "done"

    contract.provider.script(start, invalid, retry, verify)
    async with contract.builder(with_data=True).build() as agent:
        result = await agent.ask("Find the two largest rows.")
        assert result.answer == "done"
        # Invalid input was rejected before dispatch (and was visible in retry()).
        assert [t.status for t in result.tool_calls if t.name == "data__select_data"] == ["success"]
        artifact = json.loads((contract.workspace / paths[1]).read_text())
        assert [row["name"] for row in artifact["rows"]] == ["b", "c"]


async def test_data_lineage_compacts_older_artifact_without_evidence_and_keeps_pointer(contract):
    import json

    contract.project(extra="[agent.evidence_compaction]\nvisible_result_budget_bytes = 1\n"
                           "keep_recent_tool_results = 1\n")
    root = {}

    def tool_returns(req):
        return [json.loads(message["content"]) for message in req["messages"] if message["role"] == "tool"]

    def start(req):
        rows = [{f"value_{column}": row + column for column in range(12)} for row in range(5)]
        return calls(call("data__wrap_data", {"content": json.dumps(rows)}))

    def select(req):
        root.update(tool_returns(req)[-1])
        return calls(call("data__select_data", {"path": root["workspace_path"],
                                               "columns": ["value_0"], "limit": 2}))

    def reuse(req):
        results = tool_returns(req)
        original = next(item for item in results if item["source_ref"] == root["source_ref"])
        assert original["compacted"] is True
        assert original["evidence_refs"] == []
        assert results[-1].get("row_count") == 2, results[-1]  # latest derived result stays visible
        context = next(message["content"] for message in req["messages"]
                       if "[cli-agent evidence state:" in str(message.get("content", "")))
        state = json.loads(context.split("\n", 1)[1])
        assert not state["evidences"]
        catalog = state["compacted_sources"][root["source_ref"]]
        assert catalog["workspace_path"] == root["workspace_path"]
        assert catalog["records_path"] == root["records_path"]
        return calls(call("data__preview_data", {"path": catalog["workspace_path"],
                                                "records_path": catalog["records_path"]}))

    def done(req):
        page = tool_returns(req)[-1]
        if isinstance(page.get("result"), str):
            page = json.loads(page["result"])
        assert page.get("row_count") == 5, page
        return "done"

    contract.provider.script(start, select, reuse, done)
    async with contract.builder(with_data=True).build() as agent:
        result = await agent.ask("Select some rows and inspect the original data.")
        assert result.answer == "done"
