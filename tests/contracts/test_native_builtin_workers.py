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
