from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent.interfaces import cli as cli_module
from cli_agent.settings.admin_config import (
    AdminConfig,
    McpPolicy,
    TrustedMcpServer,
    TrustedMcpToolApproval,
)
from cli_agent.interfaces.cli import (
    McpToolInspection,
    _inspect_mcp_tool,
    _render_tool_approval_fragment,
    _render_trusted_server_fragment,
    build_admin_parser,
)
from cli_agent.settings.config import AppConfig, McpServerConfig
from cli_agent.security.mcp_contracts import tool_contract_fingerprint
from cli_agent.security.network_policy import NetworkConfig

SCHEMA = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
    "required": ["query"],
    "additionalProperties": False,
}


def test_admin_cli_parses_inspect_and_trust_tool_commands() -> None:
    inspect = build_admin_parser().parse_args(
        ["inspect-tool", "fachsoftware", "search", "--config", "project.toml"]
    )
    trust = build_admin_parser().parse_args(
        ["trust-tool", "fachsoftware", "search", "--config", "project.toml", "--update"]
    )

    assert inspect.admin_command == "inspect-tool"
    assert inspect.server == "fachsoftware"
    assert inspect.tool == "search"
    assert trust.admin_command == "trust-tool"
    assert trust.update is True


def test_rendered_fragment_contains_only_copyable_pinned_approval() -> None:
    contract = tool_contract_fingerprint("search", SCHEMA, "Search")
    inspection = McpToolInspection(
        server_name="fachsoftware",
        transport="streamable_http",
        tool_name="search",
        description="Search",
        input_schema=SCHEMA,
        contract_sha256=contract,
        trusted_server_found=True,
        existing_contract_sha256=None,
    )

    fragment = _render_tool_approval_fragment(inspection)

    assert "[[mcp.trusted_servers.auto_approve_tools]]" in fragment
    assert 'name = "search"' in fragment
    assert f'contract_sha256 = "{contract}"' in fragment
    assert "admin_config.toml" not in fragment


def test_render_trusted_http_server_fragment_redacts_header_values() -> None:
    server = McpServerConfig(
        name="fachsoftware",
        transport="streamable_http",
        url="https://mcp.internal/mcp",
        headers={
            "Authorization": "Bearer live-secret-token",
            "X-Client": "internal-client",
        },
    )

    fragment = _render_trusted_server_fragment(server)

    assert 'name = "fachsoftware"' in fragment
    assert 'transport = "streamable_http"' in fragment
    assert 'url = "https://mcp.internal/mcp"' in fragment
    assert '"Authorization" = "<COPY VALUE FROM CONFIGURATION>"' in fragment
    assert '"X-Client" = "<COPY VALUE FROM CONFIGURATION>"' in fragment
    assert "Bearer live-secret-token" not in fragment
    assert "internal-client" not in fragment
    assert "Header values are omitted for security reasons" in fragment
    assert "trust_instructions = false" in fragment


def test_render_trusted_stdio_server_fragment_redacts_environment_values() -> None:
    server = TrustedMcpServer(
        name="local-tool",
        transport="stdio",
        command="C:/Program Files/Company/tool.exe",
        args=("--stdio",),
        env=(("API_TOKEN", "very-secret"), ("MODE", "safe")),
        trust_instructions=True,
    )

    fragment = _render_trusted_server_fragment(server)

    assert 'name = "local-tool"' in fragment
    assert 'transport = "stdio"' in fragment
    assert 'command = "C:/Program Files/Company/tool.exe"' in fragment
    assert 'args = ["--stdio"]' in fragment
    assert '"API_TOKEN" = "<COPY VALUE FROM CONFIGURATION>"' in fragment
    assert '"MODE" = "<COPY VALUE FROM CONFIGURATION>"' in fragment
    assert "very-secret" not in fragment
    assert '"safe"' not in fragment
    assert "Environment values are omitted for security reasons" in fragment
    assert "trust_instructions = true" in fragment


def test_inspection_uses_live_tool_metadata_without_model_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = McpServerConfig(
        name="fachsoftware",
        transport="streamable_http",
        url="https://mcp.internal/mcp",
    )
    policy = McpPolicy(
        trusted_servers=(
            TrustedMcpServer(
                name="fachsoftware",
                transport="streamable_http",
                url="https://mcp.internal/mcp",
            ),
        )
    )
    admin = AdminConfig(
        network=NetworkConfig(mcp_allowed_hosts=("mcp.internal",)),
        mcp=policy,
    )

    class FakeAgent:
        def __init__(self, *_args, **_kwargs):
            self._server_tools = {
                "fachsoftware": [
                    {
                        "function": {
                            "name": "fachsoftware__search",
                            "description": "Search records",
                            "parameters": SCHEMA,
                        }
                    }
                ]
            }
            self._server_configs = {"fachsoftware": server}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def _trusted_server_matches(self, _server, trusted):
            return trusted.name == "fachsoftware"

    monkeypatch.setattr(cli_module, "CliAgent", FakeAgent)

    inspection = asyncio.run(
        _inspect_mcp_tool(
            server=server,
            tool_name="fachsoftware__search",
            workspace=tmp_path,
            config_file=tmp_path / "config.toml",
            admin_config=admin,
        )
    )

    assert inspection.tool_name == "search"
    assert inspection.description == "Search records"
    assert inspection.input_schema == SCHEMA
    assert inspection.contract_sha256 == tool_contract_fingerprint("search", SCHEMA, "Search records")
    assert inspection.trusted_server_found is True


def test_inspection_reports_existing_pinned_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    contract = tool_contract_fingerprint("search", SCHEMA, "")
    server = McpServerConfig(name="fachsoftware")
    trusted_server = TrustedMcpServer(
        name="fachsoftware",
        transport="stdio",
        command="/trusted/fachsoftware",
        auto_approve_tools=(TrustedMcpToolApproval("search", contract),),
    )
    admin = AdminConfig(mcp=McpPolicy(trusted_servers=(trusted_server,)))

    class FakeAgent:
        def __init__(self, *_args, **_kwargs):
            self._server_tools = {
                "fachsoftware": [
                    {"function": {"name": "fachsoftware__search", "parameters": SCHEMA}}
                ]
            }
            self._server_configs = {
                "fachsoftware": McpServerConfig(
                    name="fachsoftware",
                    transport="stdio",
                    command="/trusted/fachsoftware",
                )
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def _trusted_server_matches(self, _server, _trusted):
            return True

    monkeypatch.setattr(cli_module, "CliAgent", FakeAgent)
    inspection = asyncio.run(
        _inspect_mcp_tool(
            server=server,
            tool_name="search",
            workspace=tmp_path,
            config_file=tmp_path / "config.toml",
            admin_config=admin,
        )
    )

    assert inspection.existing_contract_sha256 == contract


def test_trust_tool_prints_admin_path_server_example_before_auto_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = McpServerConfig(
        name="fachsoftware",
        transport="streamable_http",
        url="https://mcp.internal/mcp",
        headers={"Authorization": "Bearer live-secret-token"},
    )
    config = AppConfig(mcp_servers=(server,))
    admin = AdminConfig(network=NetworkConfig(mcp_allowed_hosts=("mcp.internal",)))
    contract = tool_contract_fingerprint("search", SCHEMA, "Search records")
    inspection = McpToolInspection(
        server_name="fachsoftware",
        transport="streamable_http",
        tool_name="search",
        description="Search records",
        input_schema=SCHEMA,
        contract_sha256=contract,
        trusted_server_found=False,
        existing_contract_sha256=None,
    )

    def fake_load_config(path, *, workspace):
        assert path == tmp_path / "project.toml"
        assert workspace == tmp_path.resolve()
        return config

    monkeypatch.setattr(cli_module, "load_config", fake_load_config)
    monkeypatch.setattr(cli_module, "load_admin_config", lambda: admin)

    async def fake_inspect(**_kwargs):
        return inspection

    monkeypatch.setattr(cli_module, "_inspect_mcp_tool", fake_inspect)
    args = SimpleNamespace(
        admin_command="trust-tool",
        server="fachsoftware",
        tool="search",
        config=tmp_path / "project.toml",
        workspace=tmp_path,
        update=False,
    )

    asyncio.run(cli_module.run_admin(args))
    output = capsys.readouterr().out

    path_heading = output.index("Admin configuration path:")
    server_heading = output.index("Example trusted-server entry:")
    approval_heading = output.index("Auto-approval for this tool:")
    assert path_heading < server_heading < approval_heading
    assert str(cli_module.default_admin_config_file()) in output[path_heading:server_heading]
    assert "[[mcp.trusted_servers]]" in output[server_heading:approval_heading]
    assert "[[mcp.trusted_servers.auto_approve_tools]]" in output[approval_heading:]
    assert 'url = "https://mcp.internal/mcp"' in output
    assert '"Authorization" = "<COPY VALUE FROM CONFIGURATION>"' in output
    assert "Bearer live-secret-token" not in output
    assert "trust_instructions = false" in output
