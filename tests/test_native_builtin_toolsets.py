"""Native standalone agents and the shared worker exports.

Never exercise a second unguarded model-effect path in managed cli-agent.
"""
import pytest
from pydantic_ai import Agent, DeferredToolRequests
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from cli_agent.data.data_mcp_server import create_data_toolset, create_server as create_data_server
from cli_agent.data.data_operations import DataOperations
from cli_agent.okf_mcp_server.repository import OkfRepository
from cli_agent.okf_mcp_server.server import create_okf_toolset, create_server as create_okf_server
from cli_agent.platform.os_mcp_server import create_workspace_toolset, create_server as create_os_server
from cli_agent.platform.os_operations import Workspace
from cli_agent.settings.config import McpServerConfig


def scripted_model(*responses):
    responses = iter(responses)

    def request(messages, info):
        response = next(responses)
        if callable(response):
            response = response(messages, info)
        return ModelResponse(parts=[response])

    return FunctionModel(request)


@pytest.mark.parametrize("decision", [True, False])
async def test_workspace_toolset_native_mutation_requires_approval(tmp_path, decision):
    config = McpServerConfig(name="os", config={"allow_write_files": True})
    workspace = Workspace.from_directory(tmp_path, config)
    (tmp_path / "source.txt").write_text("source")
    tools = create_workspace_toolset(workspace, config)
    assert isinstance(tools, FunctionToolset)
    assert {"read_text_file", "list_files", "read_file", "search_text", "find_files",
            "file_info", "write_file", "edit_file", "delete_file", "make_directory",
            "copy_file", "move_file"} == set(tools.tools)
    assert {name for name, tool in tools.tools.items() if tool.requires_approval} == {
        "write_file", "edit_file", "delete_file", "make_directory", "copy_file", "move_file",
    }

    agent = Agent(
        scripted_model(ToolCallPart("copy_file", {"path_src": "source.txt", "path_dst": "copy.txt"}, "copy"),
                       TextPart("done")),
        toolsets=[tools], output_type=[str, DeferredToolRequests],
    )
    pending = await agent.run("Copy file")
    assert [call.tool_call_id for call in pending.output.approvals] == ["copy"]
    assert not (tmp_path / "copy.txt").exists()
    result = await agent.run(message_history=pending.all_messages(),
                             deferred_tool_results=pending.output.build_results(approvals={"copy": decision}))
    assert result.output == "done"
    assert (tmp_path / "copy.txt").exists() is decision


async def test_readonly_workspace_catalog_matches_worker(tmp_path):
    config = McpServerConfig(name="os")
    workspace = Workspace.from_directory(tmp_path, config)
    tools = create_workspace_toolset(workspace, config)
    server = create_os_server(workspace, config)
    assert {t.name for t in await server.list_tools()} == set(tools.tools) == {
        "read_text_file", "list_files", "read_file", "search_text",
        "find_files", "file_info",
    }
    (tmp_path / "public.txt").write_text("allowed")
    def verify(messages, _info):
        assert any(isinstance(p, ToolReturnPart) and "allowed" in str(p.content)
                   for m in messages for p in m.parts)
        return TextPart("read")
    agent = Agent(scripted_model(ToolCallPart("read_text_file", {"path": "public.txt"}, "read"), verify),
                  toolsets=[tools])
    assert (await agent.run("Read")).output == "read"


async def test_okf_native_toolset_matches_worker_catalog_and_reads_only_root(tmp_path):
    root = tmp_path / "knowledge"
    root.mkdir()
    (root / "index.md").write_text("[Concept](concept.md)\n")
    (root / "concept.md").write_text("---\ntype: concept\ntitle: Concept\n---\nSAFE-OKF")
    (tmp_path / "outside.md").write_text("OUTSIDE-SECRET")
    repository = OkfRepository.from_directory(root)
    tools = create_okf_toolset(repository)
    assert {t.name for t in await create_okf_server(repository).list_tools()} == set(tools.tools) == {
        "knowledge_index", "knowledge_read",
    }
    def verify(messages, _info):
        returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        assert any("SAFE-OKF" in str(p.content) for p in returns)
        assert not any("OUTSIDE-SECRET" in str(p.content) for p in returns)
        return TextPart("read")
    agent = Agent(scripted_model(ToolCallPart("knowledge_read", {"path": "concept.md"}, "safe"), verify),
                  toolsets=[tools])
    assert (await agent.run("Read")).output == "read"


async def test_native_data_without_artifact_handler_hides_raw_tools(tmp_path):
    config = McpServerConfig(name="data")
    operations = DataOperations(Workspace.from_directory(tmp_path, config))
    tools = create_data_toolset(operations, access="read")
    worker = create_data_server(operations, access="read")
    assert set(tools.tools) == {t.name for t in await worker.list_tools()}
    assert "wrap_data" in tools.tools and "export_data" in tools.tools
    def verify(_messages, info):
        names = {t.name for t in info.function_tools}
        assert "calculate" in names
        assert not names & {"wrap_data", "export_data", "select_data", "aggregate_data", "value_counts"}
        return TextPart("restricted")
    agent = Agent(scripted_model(verify), toolsets=[tools])
    assert (await agent.run("Inspect available tools")).output == "restricted"


async def test_native_data_handoff_never_returns_raw_dataset_to_model(tmp_path):
    config = McpServerConfig(name="data")
    operations = DataOperations(Workspace.from_directory(tmp_path, config))
    raw_results = []

    def store(result):
        raw_results.append(result)
        return "dataset stored: artifact-1"

    tools = create_data_toolset(operations, access="read", artifact_handler=store)
    marker = "SYNTHETIC_DATA_RAW"
    def verify(messages, _info):
        returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        assert any(p.content == "dataset stored: artifact-1" for p in returns)
        assert not any(marker in str(p.content) for p in returns)
        return TextPart("done")
    model = scripted_model(ToolCallPart("wrap_data", {"content": f"x,y\n{marker},1\n"}, "data"), verify)
    agent = Agent(model, toolsets=[tools])
    assert (await agent.run("Prepare dataset")).output == "done"
    assert len(raw_results) == 1
    assert marker in str(raw_results[0].structuredContent)


@pytest.mark.parametrize("path", ["../outside.txt", "a/../allowed.txt", ".env"])
async def test_native_workspace_denies_original_path_even_after_user_approval(tmp_path, path):
    config = McpServerConfig(name="os", config={"allow_write_files": True})
    root = tmp_path / "workspace"
    root.mkdir()
    target = tmp_path / "outside.txt"
    target.write_text("outside")
    allowed = root / "allowed.txt"
    allowed.write_text("allowed")
    secret = root / ".env"
    secret.write_text("secret")
    workspace = Workspace.from_directory(root, config)
    agent = Agent(
        scripted_model(ToolCallPart("write_file", {"path": path, "content": "tampered"}, "write"),
                       TextPart("denied")),
        toolsets=[create_workspace_toolset(workspace, config)], output_type=[str, DeferredToolRequests],
    )
    pending = await agent.run("Write")
    result = await agent.run(message_history=pending.all_messages(),
                             deferred_tool_results=pending.output.build_results(approvals={"write": True}))
    assert result.output == "denied"
    assert target.read_text() == "outside"
    assert allowed.read_text() == "allowed"
    assert secret.read_text() == "secret"


async def test_native_okf_rejects_foreign_root_path(tmp_path):
    root = tmp_path / "knowledge"
    root.mkdir()
    (root / "index.md").write_text("index")
    (tmp_path / "outside.md").write_text("OUTSIDE-SECRET")
    repository = OkfRepository.from_directory(root)

    def verify(messages, _info):
        assert not any(isinstance(p, ToolReturnPart) and "OUTSIDE-SECRET" in str(p.content)
                       for m in messages for p in m.parts)
        return TextPart("denied")

    agent = Agent(scripted_model(ToolCallPart("knowledge_read", {"path": "../outside.md"}, "outside"), verify),
                  toolsets=[create_okf_toolset(repository)])
    assert (await agent.run("Read")).output == "denied"


async def test_native_data_failed_artifact_handler_does_not_send_raw_error(tmp_path):
    operations = DataOperations(Workspace.from_directory(tmp_path, McpServerConfig(name="data")))

    def fail(_result):
        raise RuntimeError("PRIVATE_ARTIFACT_FAILURE")

    def verify(messages, _info):
        assert "PRIVATE_ARTIFACT_FAILURE" not in repr(messages)
        return TextPart("denied")

    agent = Agent(scripted_model(ToolCallPart("wrap_data", {"content": "x,y\nprivate,1\n"}, "data"), verify),
                  toolsets=[create_data_toolset(operations, access="read", artifact_handler=fail)])
    assert (await agent.run("Read")).output == "denied"


async def test_calculator_only_worker_and_native_toolset_have_same_catalog():
    operations = DataOperations(None)
    toolset = create_data_toolset(operations, access="none")
    server = create_data_server(operations, access="none")
    assert set(toolset.tools) == {t.name for t in await server.list_tools()} == {"calculate"}


async def test_workspace_toolset_requires_both_write_grants(tmp_path):
    read_only = McpServerConfig(name="os")
    write = McpServerConfig(name="os", config={"allow_write_files": True})
    tools = create_workspace_toolset(Workspace.from_directory(tmp_path, read_only), write)
    assert "write_file" not in tools.tools
    assert "copy_file" not in tools.tools


async def test_direct_calculator_requires_discovery_and_fixed_catalog():
    from cli_agent.native.local_calculator import NativeCalculatorSession

    session = NativeCalculatorSession()
    with pytest.raises(PermissionError):
        await session.call_tool("calculate", {"expression": "1+2"})
    assert [t.name for t in (await session.list_tools()).tools] == ["calculate"]
    with pytest.raises(PermissionError):
        await session.call_tool("read_text_file", {"path": ".env"})
    assert not (await session.call_tool("calculate", {"expression":"1+2"})).isError
    assert (await session.call_tool("calculate", {"expression": "__import__('os')"})).isError
    assert (await session.call_tool("calculate", {"expression": "1", "extra": 1})).isError
    assert (await session.call_tool("calculate", {"expression": 1})).isError
    session.close()
    with pytest.raises(PermissionError):
        await session.call_tool("calculate", {"expression": "1+2"})
    with pytest.raises(PermissionError):
        await session.list_tools()


def test_packaged_ui_catalogs_cover_builtin_toolsets(tmp_path):
    from cli_agent.interfaces.web_ui_locales import get_locale
    from cli_agent.runtime.skills import SKILL_TOOL_NAMES
    from cli_agent.runtime.sandbox_tools import SANDBOX_TOOL_NAMES
    from cli_agent.runtime.image_extraction import REQUEST_IMAGE_EXTRACTION
    from cli_agent.runtime.planning import REENTRY
    from cli_agent.state.plan import PLAN_TOOL_NAMES
    from cli_agent.evidence.capability import EVIDENCE_TOOL_NAMES
    from cli_agent.platform.artifact_publication import PUBLISH_TOOL_NAME
    from cli_agent.state.sub_runs import START_SUB_RUN

    config = McpServerConfig(name="os", config={"allow_write_files": True})
    workspace = Workspace.from_directory(tmp_path, config)
    # Construct catalogs only. No models or filesystem tool effects run.
    (tmp_path / "index.md").write_text("# Index", encoding="utf-8")
    os_tools = create_workspace_toolset(workspace, config, vision_config=object()).tools
    data_tools = create_data_toolset(DataOperations(workspace), access="write").tools
    okf_tools = create_okf_toolset(OkfRepository.from_directory(tmp_path)).tools
    names = {
        *("os__" + name for name in os_tools),
        *("data__" + name for name in data_tools),
        *("okf__" + name for name in okf_tools),
        *SKILL_TOOL_NAMES, *SANDBOX_TOOL_NAMES,
        *PLAN_TOOL_NAMES, *EVIDENCE_TOOL_NAMES,
        REENTRY, REQUEST_IMAGE_EXTRACTION, PUBLISH_TOOL_NAME,
        START_SUB_RUN, "vector__knowledge_search", "final_result",
    }
    for locale in ("en", "de"):
        catalog = get_locale(locale)
        assert not {name for name in names if not catalog.get("toolNames." + name)}
        assert "tools.a2aAsk" in catalog and "tools.skillTool" in catalog
