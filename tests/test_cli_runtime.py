from __future__ import annotations

import asyncio
import builtins
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent.interfaces import cli as cli_module
from cli_agent.settings.admin_config import AdminConfig, McpPolicy, TrustedMcpServer
from cli_agent.interfaces.cli import McpToolInspection
from cli_agent.settings.config import AppConfig, McpServerConfig, ModelConfig


def _args(tmp_path: Path, **overrides):
    values = dict(
        config=None,
        model=None,
        os_access=None,
        context_files=[],
        prompt_file=None,
        output=None,
        overwrite_output=False,
        approve_tool=[],
        add_web_context=[],
        debug=False,
        workspace=tmp_path,
        prompt=[],
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _patch_runtime(monkeypatch: pytest.MonkeyPatch, captured: dict) -> None:
    config = AppConfig(
        model=ModelConfig(
            provider="openai",
            model="test-model",
            base_url="http://localhost:11434/v1",
        )
    )

    class FakeAgent:
        def __init__(self, *_args, **_kwargs):
            captured["constructed"] = True
            captured.setdefault("prompts", [])

        async def __aenter__(self):
            captured["entered"] = True
            return self

        async def __aexit__(self, *_args):
            captured["exited"] = True
            return None

        async def ask(self, prompt):
            captured["prompts"].append(prompt)
            if prompt == "boom":
                raise ValueError("agent failed")
            return f"answer:{prompt}"

    monkeypatch.setattr(cli_module, "load_config", lambda _path: config)
    monkeypatch.setattr(cli_module, "load_admin_config", lambda: AdminConfig())
    monkeypatch.setattr(cli_module, "configure_logging", lambda _config: None)
    monkeypatch.setattr(cli_module, "WebContextCliAgent", FakeAgent)
    monkeypatch.setattr(
        cli_module,
        "create_model_client",
        lambda *_args, **_kwargs: SimpleNamespace(
            model="test-model",
            base_url="http://localhost:11434/v1",
        ),
    )


def test_approve_tool_call_fails_closed_without_tty(monkeypatch) -> None:
    monkeypatch.setattr(cli_module.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert asyncio.run(cli_module.approve_tool_call("os__write_file", {"path": "a.txt"})) is False


def test_approve_tool_call_supports_session_approval(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli_module.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(builtins, "input", lambda _prompt: "s")

    result = asyncio.run(cli_module.approve_tool_call("os__write_file", {"path": "a.txt"}))

    assert result == "session"
    assert "Explicit approval required" in capsys.readouterr().out


@pytest.mark.parametrize(("answer", "expected"), [("ja", True), ("yes", True), ("n", False), ("", False)])
def test_approve_tool_call_normalizes_yes_and_no(monkeypatch, answer, expected) -> None:
    monkeypatch.setattr(cli_module.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(builtins, "input", lambda _prompt: answer)
    assert asyncio.run(cli_module.approve_tool_call("tool", {})) is expected


def test_parser_combines_data_with_os_access_modes() -> None:
    payload_only = cli_module.build_parser().parse_args(["--with-data"])
    read = cli_module.build_parser().parse_args(
        ["--with-os-read", "--with-data"]
    )
    write = cli_module.build_parser().parse_args(
        ["--with-os-write", "--with-data"]
    )

    assert payload_only.with_data is True
    assert payload_only.os_access is None
    assert read.with_data is True
    assert read.os_access == "read"
    assert write.with_data is True
    assert write.os_access == "write"


def test_invalid_os_access_mode_is_rejected() -> None:
    with pytest.raises(ValueError, match="Unsupported OS MCP access mode"):
        cli_module._os_mcp_server_config("admin")


def test_exception_details_flattens_and_deduplicates_exception_groups() -> None:
    exc = ExceptionGroup(
        "outer",
        [
            ValueError("bad value"),
            ExceptionGroup("nested", [RuntimeError("broken"), ValueError("bad value")]),
        ],
    )

    assert cli_module.exception_details(exc) == "ValueError: bad value\nRuntimeError: broken"


def test_exception_details_keeps_exception_type_for_empty_message() -> None:
    assert cli_module.exception_details(RuntimeError()) == "RuntimeError"


def test_print_error_uses_compact_message_without_debug(capsys) -> None:
    cli_module.print_error(ValueError("invalid"), debug=False)
    captured = capsys.readouterr()
    assert captured.out == "Fehler: ValueError: invalid\n"
    assert captured.err == ""


def test_print_error_emits_traceback_in_debug_mode(capsys) -> None:
    try:
        raise ValueError("invalid")
    except ValueError as exc:
        cli_module.print_error(exc, debug=True)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ValueError: invalid" in captured.err
    assert "Traceback" in captured.err


def test_inspection_rejects_built_in_mcp_tools_before_starting_agent(tmp_path) -> None:
    server = McpServerConfig(name="os", command="ignored", built_in=True)
    with pytest.raises(ValueError, match="Built-in MCP tools cannot be granted permanent admin auto-approvals\\."):
        asyncio.run(
            cli_module._inspect_mcp_tool(
                server=server,
                tool_name="os__read_text_file",
                workspace=tmp_path,
                config_file=tmp_path / "config.toml",
                admin_config=AdminConfig(),
            )
        )


def test_inspection_rejects_empty_native_tool_name(tmp_path) -> None:
    server = McpServerConfig(name="fachsoftware", command="ignored")
    with pytest.raises(ValueError, match="Toolname darf nicht leer sein"):
        asyncio.run(
            cli_module._inspect_mcp_tool(
                server=server,
                tool_name="fachsoftware__",
                workspace=tmp_path,
                config_file=tmp_path / "config.toml",
                admin_config=AdminConfig(),
            )
        )


def test_inspection_reports_missing_tool_and_available_names(tmp_path, monkeypatch) -> None:
    server = McpServerConfig(name="fachsoftware", command="ignored")

    class FakeAgent:
        def __init__(self, *_args, **_kwargs):
            self._server_tools = {
                "fachsoftware": [
                    {"function": {"name": "fachsoftware__search"}},
                    {"function": {"name": "fachsoftware__status"}},
                ]
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(cli_module, "CliAgent", FakeAgent)

    with pytest.raises(ValueError, match="MCP server 'fachsoftware' does not offer tool 'delete'\\. Available tools: fa"):
        asyncio.run(
            cli_module._inspect_mcp_tool(
                server=server,
                tool_name="delete",
                workspace=tmp_path,
                config_file=tmp_path / "config.toml",
                admin_config=AdminConfig(),
            )
        )


@pytest.mark.parametrize("command", ["inspect-tool", "trust-tool"])
@pytest.mark.parametrize("source", ["user_only", "project_only", "project_override"])
@pytest.mark.parametrize("explicit_workspace", [False, True])
def test_run_admin_uses_effective_mcp_configuration(
    tmp_path, monkeypatch, capsys, command, source, explicit_workspace
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_file = tmp_path / "config.toml"
    user_url = "http://localhost:9001/mcp"
    project_url = "http://localhost:9002/mcp"

    def server_config(url: str) -> str:
        return (
            '[[mcp_servers]]\n'
            'name = "fachsoftware"\n'
            'transport = "streamable_http"\n'
            f'url = "{url}"\n'
        )

    config_file.write_text(
        server_config(user_url) if source != "project_only" else "",
        encoding="utf-8",
    )
    if source != "user_only":
        project_file = workspace / ".cli-agent" / "project.toml"
        project_file.parent.mkdir()
        project_file.write_text(server_config(project_url), encoding="utf-8")

    expected_url = user_url if source == "user_only" else project_url
    admin_policy = AdminConfig()
    monkeypatch.setattr(cli_module, "load_admin_config", lambda: admin_policy)

    async def fake_inspect(**kwargs):
        server = kwargs["server"]
        assert server.name == "fachsoftware"
        assert server.url == expected_url
        assert kwargs["workspace"] == workspace.resolve()
        assert kwargs["config_file"] == config_file
        assert kwargs["admin_config"] is admin_policy
        assert kwargs["tool_name"] == "search"
        return McpToolInspection(
            server_name=server.name,
            transport=server.transport,
            tool_name="search",
            description="Search records",
            input_schema={"type": "object"},
            contract_sha256="test-contract",
            trusted_server_found=False,
            existing_contract_sha256=None,
        )

    monkeypatch.setattr(cli_module, "_inspect_mcp_tool", fake_inspect)
    argv = [command, "fachsoftware", "search", "--config", str(config_file)]
    if explicit_workspace:
        monkeypatch.chdir(tmp_path)
        argv += ["--workspace", str(workspace)]
    else:
        monkeypatch.chdir(workspace)

    asyncio.run(cli_module.run_admin(cli_module.build_admin_parser().parse_args(argv)))

    output = capsys.readouterr().out
    assert "Contract: test-contract" in output
    if command == "trust-tool":
        assert f'url = "{expected_url}"' in output
        assert 'contract_sha256 = "test-contract"' in output
        assert "admin configuration was NOT modified" in output
    else:
        assert "[[mcp.trusted_servers.auto_approve_tools]]" not in output


def test_run_admin_inspect_prints_contract_without_policy_fragment(tmp_path, monkeypatch, capsys) -> None:
    server = McpServerConfig(name="fachsoftware", command="ignored")
    config = AppConfig(mcp_servers=(server,))
    inspection = McpToolInspection(
        server_name="fachsoftware",
        transport="stdio",
        tool_name="search",
        description="Search records",
        input_schema={"type": "object"},
        contract_sha256="abc123",
        trusted_server_found=False,
        existing_contract_sha256=None,
    )
    monkeypatch.setattr(cli_module, "load_config", lambda _path, *, workspace=None: config)
    monkeypatch.setattr(cli_module, "load_admin_config", lambda: AdminConfig())

    async def fake_inspect(**_kwargs):
        return inspection

    monkeypatch.setattr(cli_module, "_inspect_mcp_tool", fake_inspect)

    asyncio.run(
        cli_module.run_admin(
            SimpleNamespace(
                config=None,
                workspace=tmp_path,
                server="fachsoftware",
                tool="search",
                admin_command="inspect-tool",
                update=False,
            )
        )
    )

    output = capsys.readouterr().out
    assert "MCP-Server: fachsoftware (stdio)" in output
    assert "Beschreibung: Search records" in output
    assert "Contract: abc123" in output
    assert "[[mcp.trusted_servers.auto_approve_tools]]" not in output


def test_run_admin_rejects_missing_workspace_before_inspection(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli_module, "load_config", lambda _path, *, workspace=None: AppConfig())
    monkeypatch.setattr(cli_module, "load_admin_config", lambda: AdminConfig())
    missing = tmp_path / "missing"

    with pytest.raises(ValueError, match="Arbeitsordner existiert nicht"):
        asyncio.run(
            cli_module.run_admin(
                SimpleNamespace(
                    config=None,
                    workspace=missing,
                    server="fachsoftware",
                    tool="search",
                    admin_command="inspect-tool",
                    update=False,
                )
            )
        )


def test_run_admin_rejects_unknown_server(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli_module, "load_config", lambda _path, *, workspace=None: AppConfig())
    monkeypatch.setattr(cli_module, "load_admin_config", lambda: AdminConfig())

    with pytest.raises(ValueError, match="nicht definiert"):
        asyncio.run(
            cli_module.run_admin(
                SimpleNamespace(
                    config=None,
                    workspace=tmp_path,
                    server="fachsoftware",
                    tool="search",
                    admin_command="inspect-tool",
                    update=False,
                )
            )
        )


@pytest.mark.parametrize(
    ("trusted", "existing", "message"),
    [
        (False, None, "identity-matching"),
        (True, None, "existing pinned auto-approval"),
    ],
)
def test_run_admin_update_requires_trusted_server_and_existing_pin(
    tmp_path,
    monkeypatch,
    trusted,
    existing,
    message,
) -> None:
    server = McpServerConfig(name="fachsoftware", command="ignored")
    monkeypatch.setattr(cli_module, "load_config", lambda _path, *, workspace=None: AppConfig(mcp_servers=(server,)))
    monkeypatch.setattr(cli_module, "load_admin_config", lambda: AdminConfig())

    async def fake_inspect(**_kwargs):
        return McpToolInspection(
            server_name="fachsoftware",
            transport="stdio",
            tool_name="search",
            description="",
            input_schema={},
            contract_sha256="new",
            trusted_server_found=trusted,
            existing_contract_sha256=existing,
        )

    monkeypatch.setattr(cli_module, "_inspect_mcp_tool", fake_inspect)

    with pytest.raises(ValueError, match=message):
        asyncio.run(
            cli_module.run_admin(
                SimpleNamespace(
                    config=None,
                    workspace=tmp_path,
                    server="fachsoftware",
                    tool="search",
                    admin_command="trust-tool",
                    update=True,
                )
            )
        )


def test_run_admin_update_warns_when_contract_changed(tmp_path, monkeypatch, capsys) -> None:
    server = McpServerConfig(name="fachsoftware", command="ignored")
    monkeypatch.setattr(cli_module, "load_config", lambda _path, *, workspace=None: AppConfig(mcp_servers=(server,)))
    monkeypatch.setattr(cli_module, "load_admin_config", lambda: AdminConfig())

    async def fake_inspect(**_kwargs):
        return McpToolInspection(
            server_name="fachsoftware",
            transport="stdio",
            tool_name="search",
            description="",
            input_schema={},
            contract_sha256="new-contract",
            trusted_server_found=True,
            existing_contract_sha256="old-contract",
        )

    monkeypatch.setattr(cli_module, "_inspect_mcp_tool", fake_inspect)

    asyncio.run(
        cli_module.run_admin(
            SimpleNamespace(
                config=None,
                workspace=tmp_path,
                server="fachsoftware",
                tool="search",
                admin_command="trust-tool",
                update=True,
            )
        )
    )

    output = capsys.readouterr().out
    assert "Previous contract: old-contract" in output
    assert "tool contract has changed" in output
    assert "admin configuration was NOT modified" in output
    assert "contract_sha256 = \"new-contract\"" in output


def test_run_admin_reports_unchanged_contract(tmp_path, monkeypatch, capsys) -> None:
    server = McpServerConfig(name="fachsoftware", command="ignored")
    monkeypatch.setattr(cli_module, "load_config", lambda _path, *, workspace=None: AppConfig(mcp_servers=(server,)))
    monkeypatch.setattr(cli_module, "load_admin_config", lambda: AdminConfig())

    async def fake_inspect(**_kwargs):
        return McpToolInspection(
            server_name="fachsoftware",
            transport="stdio",
            tool_name="search",
            description="",
            input_schema={},
            contract_sha256="same-contract",
            trusted_server_found=True,
            existing_contract_sha256="same-contract",
        )

    monkeypatch.setattr(cli_module, "_inspect_mcp_tool", fake_inspect)

    asyncio.run(
        cli_module.run_admin(
            SimpleNamespace(
                config=None,
                workspace=tmp_path,
                server="fachsoftware",
                tool="search",
                admin_command="trust-tool",
                update=True,
            )
        )
    )

    assert "tool contract is unchanged" in capsys.readouterr().out


def test_run_rejects_missing_workspace_before_agent_construction(tmp_path, monkeypatch) -> None:
    captured = {}
    _patch_runtime(monkeypatch, captured)
    missing = tmp_path / "missing"

    with pytest.raises(ValueError, match="Arbeitsordner existiert nicht"):
        asyncio.run(cli_module.run(_args(missing, prompt=["hello"])))

    assert "constructed" not in captured


def test_interactive_mode_ignores_empty_input_runs_prompt_and_quits(tmp_path, monkeypatch, capsys) -> None:
    captured = {}
    _patch_runtime(monkeypatch, captured)
    answers = iter(["", "hello", "quit"])
    monkeypatch.setattr(builtins, "input", lambda _prompt: next(answers))

    asyncio.run(cli_module.run(_args(tmp_path)))

    assert captured["prompts"] == ["hello"]
    output = capsys.readouterr().out
    assert "Interactive mode" in output
    assert "answer:hello" in output


@pytest.mark.parametrize("audit_enabled, remote_enabled", [(False, False), (True, False), (True, True)])
def test_interactive_mode_applies_security_audit_before_context_entry(
    tmp_path, monkeypatch, capsys, audit_enabled, remote_enabled,
) -> None:
    import json

    from cli_agent.security import audit as audit_module
    from cli_agent.security.audit_remote import RemoteAuditConfig

    captured = {}
    _patch_runtime(monkeypatch, captured)
    remote = RemoteAuditConfig(
        enabled=remote_enabled,
        endpoint="https://collector.example/v1/logs" if remote_enabled else "",
    )
    policy = AdminConfig(
        security_audit_enabled=audit_enabled,
        security_audit_revision="interactive-test",
        security_audit_remote=remote,
    )
    monkeypatch.setattr(cli_module, "load_admin_config", lambda: policy)
    remote_records = []
    remote_configs = []

    def fake_remote_sink(config):
        remote_configs.append(config)
        return SimpleNamespace(emit=remote_records.append) if config.enabled else None

    monkeypatch.setattr(audit_module, "remote_audit_sink", fake_remote_sink)
    base_agent = cli_module.WebContextCliAgent

    class AuditedAgent(base_agent):
        async def __aenter__(self):
            assert hasattr(self, "_security_audit") is audit_enabled
            audit_module.record_security_event(self, "mcp_connection", "connected")
            return await super().__aenter__()

        async def ask(self, prompt):
            audit_module.record_security_event(self, "tool_approval", "approved")
            audit_module.record_security_event(self, "tool_dispatch", "started")
            return await super().ask(prompt)

    monkeypatch.setattr(cli_module, "WebContextCliAgent", AuditedAgent)
    answers = iter(["hello", "quit"])
    monkeypatch.setattr(builtins, "input", lambda _prompt: next(answers))

    asyncio.run(cli_module.run(_args(tmp_path)))

    assert captured["prompts"] == ["hello"]
    assert captured["entered"] and captured["exited"]
    output = capsys.readouterr().err
    records = [json.loads(line) for line in output.splitlines()]
    if audit_enabled:
        assert remote_configs == [remote]
        assert [r["event"] for r in records] == [
            "policy_active", "mcp_connection", "tool_approval", "tool_dispatch",
        ]
        assert [r["sequence"] for r in records] == [1, 2, 3, 4]
        assert len({r["session"] for r in records}) == 1
        assert all(r["policy_revision"] == "interactive-test" for r in records)
        assert "".join(remote_records) == (output if remote_enabled else "")
    else:
        assert records == remote_configs == remote_records == []


def test_interactive_mode_reports_agent_error_and_exits_cleanly_on_eof(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    captured = {}
    _patch_runtime(monkeypatch, captured)
    calls = iter(["boom"])

    def fake_input(_prompt):
        try:
            return next(calls)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr(builtins, "input", fake_input)

    asyncio.run(cli_module.run(_args(tmp_path)))

    assert captured["prompts"] == ["boom"]
    assert "Fehler: ValueError: agent failed" in capsys.readouterr().out


def test_interactive_mode_exits_on_keyboard_interrupt(tmp_path, monkeypatch, capsys) -> None:
    captured = {}
    _patch_runtime(monkeypatch, captured)

    def interrupt(_prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr(builtins, "input", interrupt)
    asyncio.run(cli_module.run(_args(tmp_path)))

    assert captured["prompts"] == []
    assert capsys.readouterr().out.endswith("\n")


def test_main_reports_runtime_error_and_exits_one(monkeypatch, capsys) -> None:
    async def fail(_args):
        raise ValueError("broken run")

    monkeypatch.setattr(cli_module, "run", fail)
    monkeypatch.setattr(sys, "argv", ["cli-agent", "hello"])

    with pytest.raises(SystemExit) as exc_info:
        cli_module.main()

    assert exc_info.value.code == 1
    assert "Fehler: ValueError: broken run" in capsys.readouterr().out


def test_main_dispatches_admin_subcommand(monkeypatch) -> None:
    captured = {}

    async def fake_run_admin(args):
        captured["command"] = args.admin_command
        captured["server"] = args.server
        captured["tool"] = args.tool

    monkeypatch.setattr(cli_module, "run_admin", fake_run_admin)
    monkeypatch.setattr(sys, "argv", ["cli-agent", "admin", "inspect-tool", "srv", "tool"])

    cli_module.main()

    assert captured == {"command": "inspect-tool", "server": "srv", "tool": "tool"}


def test_admin_parser_supports_explicit_workspace_access_flags() -> None:
    inspect_read = cli_module.build_admin_parser().parse_args(
        ["inspect-tool", "validator", "run", "--with-os-read"]
    )
    trust_write = cli_module.build_admin_parser().parse_args(
        ["trust-tool", "validator", "run", "--with-os-write"]
    )

    assert inspect_read.os_access == "read"
    assert trust_write.os_access == "write"


def test_admin_parser_rejects_combined_workspace_access_flags() -> None:
    with pytest.raises(SystemExit):
        cli_module.build_admin_parser().parse_args(
            [
                "inspect-tool",
                "validator",
                "run",
                "--with-os-read",
                "--with-os-write",
            ]
        )


def test_inspection_requires_explicit_workspace_access_for_trusted_stdio(
    tmp_path: Path,
) -> None:
    server = McpServerConfig(name="validator")
    admin = AdminConfig(
        mcp=McpPolicy(
            trusted_servers=(
                TrustedMcpServer(
                    name="validator",
                    transport="stdio",
                    command="/trusted/validator",
                    required_workspace_access="read",
                ),
            )
        )
    )

    with pytest.raises(PermissionError, match="--with-os-read"):
        asyncio.run(
            cli_module._inspect_mcp_tool(
                server=server,
                tool_name="run",
                workspace=tmp_path,
                config_file=tmp_path / "config.toml",
                admin_config=admin,
            )
        )


def test_inspection_accepts_explicit_workspace_access_for_trusted_stdio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = McpServerConfig(name="validator")
    admin = AdminConfig(
        mcp=McpPolicy(
            trusted_servers=(
                TrustedMcpServer(
                    name="validator",
                    transport="stdio",
                    command="/trusted/validator",
                    required_workspace_access="read",
                ),
            )
        )
    )
    captured = {}

    class FakeAgent:
        def __init__(self, *_args, **kwargs):
            captured["workspace_access"] = kwargs["workspace_access"]
            self._server_tools = {
                "validator": [
                    {
                        "function": {
                            "name": "validator__run",
                            "description": "run",
                            "parameters": {"type": "object"},
                        }
                    }
                ]
            }
            self._server_configs = {"validator": server}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def _trusted_server_matches(self, *_args):
            return True

    monkeypatch.setattr(cli_module, "CliAgent", FakeAgent)

    inspection = asyncio.run(
        cli_module._inspect_mcp_tool(
            server=server,
            tool_name="run",
            workspace=tmp_path,
            config_file=tmp_path / "config.toml",
            admin_config=admin,
            workspace_access="read",
        )
    )

    assert captured["workspace_access"] == "read"
    assert inspection.tool_name == "run"


@pytest.mark.parametrize("required_workspace_access", ["none", "read", "write"])
def test_render_trusted_stdio_server_fragment_preserves_workspace_access(
    required_workspace_access: str,
) -> None:
    server = TrustedMcpServer(
        name="validator",
        transport="stdio",
        command="/trusted/validator",
        required_workspace_access=required_workspace_access,
    )

    fragment = cli_module._render_trusted_server_fragment(server)

    assert (
        f'required_workspace_access = "{required_workspace_access}"'
        in fragment
    )
