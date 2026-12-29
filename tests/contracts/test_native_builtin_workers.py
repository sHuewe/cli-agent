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


async def test_data_artifact_pipeline_without_os_access(contract):
    import json
    from cli_agent.security.mcp_result_artifacts import McpResultArtifacts

    contract.project()
    (contract.workspace / "private.json").write_text('[{"v":1234}]', encoding="utf-8")
    foreign = McpResultArtifacts(contract.workspace, ())
    foreign_path = foreign.save('[{"v":7654}]', structured=True)
    artifact_refs = []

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
        return calls(call("data__analyze_intervals", {
            "path": artifact["workspace_path"], "records_path": artifact["records_path"],
            "time_column": "t", "value_column": "v", "condition": "gt", "threshold": 0,
            "max_gap_seconds": 10,
        }))

    def export(req):
        artifact = last_tool(req)
        artifact_refs.append(artifact["workspace_path"])
        assert artifact["summary"]["total_seconds"] == 8
        return calls(call("data__export_data", {
            "path": artifact["workspace_path"], "records_path": artifact["records_path"],
            "format": "csv",
        }))

    def publish(req):
        artifact = last_tool(req)
        artifact_refs.append(artifact["workspace_path"])
        return calls(call("agent__publish_artifact", {
            "path": artifact["workspace_path"], "filename": "intervals.csv",
        }))

    def deny_workspace(req):
        return calls(call("data__preview_data", {"path": "private.json"}))

    def deny_foreign(req):
        assert not contains(req, "1234")
        return calls(call("data__preview_data", {"path": foreign_path}))

    def verify(req):
        assert not contains(req, "7654")
        return "done"

    contract.provider.script(start, analyze, export, publish, deny_workspace, deny_foreign, verify)
    try:
        async with contract.builder(with_data=True).build() as agent:
            result = await agent.ask("Analyze and export the dataset")
            assert result.answer == "done"
            assert len(artifact_refs) == 3
            assert "integral_value_seconds" in (contract.workspace / artifact_refs[-1]).read_text()
            assert any(t.name == "agent__publish_artifact" and t.status == "success" for t in result.tool_calls)
            rejected = [t for t in result.tool_calls if t.name == "data__preview_data"]
            assert len(rejected) == 2 and all(t.status == "error" for t in rejected)
        assert all(not (contract.workspace / ref).exists() for ref in artifact_refs)
        assert (contract.workspace / foreign_path).is_file()
    finally:
        foreign.cleanup()
