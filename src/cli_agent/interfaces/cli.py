from __future__ import annotations

from cli_agent.settings.config import knowledge_agent_options, vision_agent_options
from cli_agent.settings.project_config import agent_role_options

import argparse
import asyncio
import json
import logging
import sys
import traceback
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from cli_agent import __version__
from cli_agent.settings.admin_config import AdminConfig, default_admin_config_file, load_admin_config
from cli_agent.runtime.agent import CliAgent
from cli_agent.interfaces.approval_display import approval_arguments as _approval_arguments
from cli_agent.settings.config import AppConfig, McpServerConfig, default_config_file, load_config
from cli_agent.context.file_context import (
    ContextFileCliAgent as WebContextCliAgent,
    is_local_agent_command,
    prepare_file_options,
)
from cli_agent.platform.execution import (
    ExecutionDependencies,
    OneShotRunOptions,
    apply_model_override,
    build_preapproval_callback,
    apply_workspace_access_override,
    apply_data_override,
    apply_named_mcp_overrides,
    data_mcp_server_config,
    os_mcp_server_config,
    run_once,
    resolve_excluded_paths,
)
from cli_agent.platform.logging_setup import configure_logging, process_log_file
from cli_agent.platform.debug_export import DebugExport, require_debug_export, validate_debug_name
from cli_agent.settings.debug_policy import effective_debug_config
from cli_agent.security.mcp_contracts import tool_contract_fingerprint
from cli_agent.models.model_factory import create_model_client
from cli_agent.models.prompt_template import PromptTemplate, parse_variable_assignments
from cli_agent.interfaces.terminal_output import sanitize_terminal_text
from cli_agent.platform.workspace_access import normalize_workspace_access, workspace_access_allows
from cli_agent.platform.os_operations import Workspace

OS_MCP_SERVER_NAME = "os"
DATA_MCP_SERVER_NAME = "data"
REDACTED_CONFIG_VALUE = "<COPY VALUE FROM CONFIGURATION>"
logger = logging.getLogger("cli_agent.interfaces.cli")


async def _show_mcp_user_message(
    content: str,
    source: str | None,
) -> None:
    safe_content = sanitize_terminal_text(
        content,
        multiline=True,
        escape_invisible_formatting=True,
        escape_literal_backslashes=True,
    )
    if source:
        safe_source = sanitize_terminal_text(
            source,
            multiline=False,
            escape_invisible_formatting=True,
            escape_literal_backslashes=True,
        )
        print(f"\n[MCP {safe_source}] {safe_content}")
    else:
        print(f"\n[MCP] {safe_content}")


def _status_text(value: object) -> str:
    return sanitize_terminal_text(
        str(value),
        multiline=False,
        escape_invisible_formatting=True,
    )



@dataclass(frozen=True)
class McpToolInspection:
    server_name: str
    transport: str
    tool_name: str
    description: str
    input_schema: Any
    contract_sha256: str
    trusted_server_found: bool
    existing_contract_sha256: str | None


class _InspectionModel:
    model = "mcp-contract-inspection"
    base_url = "local://not-used"

    async def chat(self, *_args, **_kwargs):
        raise RuntimeError("MCP inspection mode does not make model requests.")


async def approve_tool_call(tool_name: str, arguments: dict[str, object]) -> bool | str:
    if not sys.stdin.isatty():
        return False
    safe_tool_name = sanitize_terminal_text(
        tool_name,
        multiline=False,
        escape_invisible_formatting=True,
        escape_literal_backslashes=True,
    )
    print(
        "\nExplicit approval required: "
        f"{safe_tool_name}({_approval_arguments(arguments)})"
    )
    answer = await asyncio.to_thread(input, "Execute action? [y]es / [s] approve this tool for this session / [N]o ")
    normalized = answer.strip().casefold()
    if normalized in {"s", "session"}:
        return "session"
    return normalized in {"j", "ja", "y", "yes"}


def build_approval_callback(preapproved_tools: Iterable[str]) -> Callable[[str, dict[str, object]], Awaitable[bool | str]]:
    return build_preapproval_callback(
        preapproved_tools,
        fallback=approve_tool_call,
    )


def _web_ui_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Web UI port must be an integer from 1 to 65535.") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("Web UI port must be an integer from 1 to 65535.")
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli-agent", description="General local agent using configurable MCP servers")
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument("prompt", nargs="*", help="Optional one-shot prompt; omit it for interactive mode")
    parser.add_argument("--workspace", type=Path, default=Path.cwd(), help="Fixed workspace directory (default: current directory)")
    parser.add_argument("--config", type=Path, default=None, help=f"Configuration file (default: {default_config_file()})")
    parser.add_argument("--model", default=None, help="Override model.model from the configuration file")
    parser.add_argument(
        "--response-format",
        choices=("text", "json"),
        default="text",
        help=(
            "Expected final response format. 'text' is the default; 'json' "
            "requires syntactically valid JSON and triggers up to two format "
            "correction attempts."
        ),
    )
    os_access = parser.add_mutually_exclusive_group()
    os_access.add_argument("--with-os-read", action="store_const", const="read", dest="os_access", help="Enable the built-in workspace OS MCP server with read-only access. Overrides an 'os' MCP server from the config.")
    os_access.add_argument("--with-os-write", action="store_const", const="write", dest="os_access", help="Enable the built-in workspace OS MCP server with read and write access. Overrides an 'os' MCP server from the config.")
    parser.add_argument("--with-mcp", action="append", default=[], metavar="NAME", help="Enable an admin-defined MCP server for this run; repeat for multiple servers.")
    parser.add_argument(
        "--with-data",
        action="store_true",
        help=(
            "Enable the built-in Data MCP server for session artifacts. "
            "Regular workspace file access requires --with-os-read/--with-os-write."
        ),
    )
    parser.add_argument(
        "--exclude-path",
        action="append",
        type=Path,
        default=[],
        metavar="PATH",
        help=(
            "Hide one workspace-relative file or directory from enabled built-in "
            "OS/Data MCP servers. The path cannot be read or modified through "
            "those servers. Repeat for multiple paths."
        ),
    )
    parser.add_argument(
        "--context-file",
        "--add-file-context",
        dest="context_files",
        action="append",
        type=Path,
        default=[],
        metavar="FILE",
        help=(
            "Add one explicit UTF-8 text file from the workspace as "
            "untrusted reference context. Repeat for multiple files. "
            "--add-file-context is an alias."
        ),
    )
    parser.add_argument("--prompt-file", type=Path, default=None, metavar="FILE", help="Read the one-shot user prompt from one explicit UTF-8 text file inside the workspace. Supports {{var:name}} template variables.")
    parser.add_argument("--var", action="append", default=[], metavar="NAME=VALUE", help="Set one prompt-template variable. Repeat for multiple variables.")
    parser.add_argument("--output", type=Path, default=None, metavar="FILE", help="Write the latest model answer to a workspace-local UTF-8 text file in addition to stdout.")
    parser.add_argument("--overwrite-output", action="store_true", help="Allow --output to replace an existing regular file. Requires --output.")
    parser.add_argument("--ai-label", choices=("none", "sidecar", "inline"), default=None,
                        help="Label explicit model output files; admin minimum takes precedence.")
    parser.add_argument("--ai-label-position", choices=("start", "end"), default=None,
                        help="Position of inline labels on MD/TXT output (default: end).")
    parser.add_argument("--approve-tool", action="append", default=[], metavar="TOOL", help="Pre-approve one exact exposed tool name for this process run; repeat for multiple tools.")
    parser.add_argument("--add-web-context", action="append", default=[], metavar="URL", help="Load a web URL before processing the prompt; repeat for multiple URLs.")
    parser.add_argument("--with-web-ui", action="store_true", help="Run interactive mode in a localhost-only browser UI. Requires the optional web extra.")
    parser.add_argument("--web-ui-port", type=_web_ui_port, default=None, metavar="PORT",
                        help="Fixed localhost Web UI port (default: automatically selected). Requires --with-web-ui.")
    parser.add_argument("--skill", action="append", default=[], metavar="NAME", help="Activate a configured Agent Skill; repeat for multiple skills.")
    parser.add_argument("--debug", action="store_true", help="Show a complete traceback when an error occurs")
    parser.add_argument("--debug-trace", action="store_true", help="Record a sensitive local session trace (requires admin grant).")
    parser.add_argument("--debug-name", type=validate_debug_name, default=None, metavar="NAME",
                        help="Export sensitive experiment diagnostics to .cli-agent/debug/NAME (requires admin grant; terminal CLI only).")
    return parser


def _add_admin_workspace_access_arguments(parser: argparse.ArgumentParser) -> None:
    os_access = parser.add_mutually_exclusive_group()
    os_access.add_argument(
        "--with-os-read",
        action="store_const",
        const="read",
        dest="os_access",
        help=(
            "Explicitly grant read-only workspace access while starting the MCP "
            "server for contract inspection."
        ),
    )
    os_access.add_argument(
        "--with-os-write",
        action="store_const",
        const="write",
        dest="os_access",
        help=(
            "Explicitly grant read and write workspace access while starting the "
            "MCP server for contract inspection."
        ),
    )


def build_admin_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli-agent admin", description="Inspect MCP tool contracts and generate admin-policy fragments. These commands never modify admin_config.toml.")
    subparsers = parser.add_subparsers(dest="admin_command", required=True)
    inspect_tool = subparsers.add_parser("inspect-tool", help="Inspect the current MCP tool schema and contract fingerprint.")
    inspect_tool.add_argument("server", help="Configured MCP server name")
    inspect_tool.add_argument("tool", help="Native MCP tool name")
    inspect_tool.add_argument("--config", type=Path, default=None)
    inspect_tool.add_argument(
        "--workspace", type=Path, default=Path.cwd(),
        help="Workspace whose .cli-agent/project.toml overrides the user configuration (default: current directory).",
    )
    _add_admin_workspace_access_arguments(inspect_tool)
    trust_tool = subparsers.add_parser("trust-tool", help="Generate a pinned auto-approval fragment for one MCP tool.")
    trust_tool.add_argument("server", help="Configured MCP server name")
    trust_tool.add_argument("tool", help="Native MCP tool name")
    trust_tool.add_argument("--config", type=Path, default=None)
    trust_tool.add_argument(
        "--workspace", type=Path, default=Path.cwd(),
        help="Workspace whose .cli-agent/project.toml overrides the user configuration (default: current directory).",
    )
    trust_tool.add_argument("--update", action="store_true", help="Compare against an existing pinned approval and print a replacement fragment. The admin policy is never written automatically.")
    _add_admin_workspace_access_arguments(trust_tool)
    return parser


def _os_mcp_server_config(access: str) -> McpServerConfig:
    return os_mcp_server_config(access)


def _data_mcp_server_config(access: str) -> McpServerConfig:
    return data_mcp_server_config(access)


def apply_mcp_cli_overrides(
    config: AppConfig,
    *,
    os_access: str | None,
    with_data: bool = False,
) -> AppConfig:
    config = apply_workspace_access_override(
        config,
        workspace_access=os_access,
    )
    return apply_data_override(
        config,
        enabled=with_data,
        workspace_access=os_access,
    )


def apply_model_cli_override(config: AppConfig, *, model: str | None) -> AppConfig:
    return apply_model_override(config, model=model)


def exception_details(exc: BaseException) -> str:
    leaves: list[str] = []

    def collect(current: BaseException) -> None:
        nested = getattr(current, "exceptions", None)
        if nested:
            for child in nested:
                collect(child)
            return
        message = str(current).strip()
        label = type(current).__name__
        leaves.append(f"{label}: {message}" if message else label)

    collect(exc)
    return "\n".join(dict.fromkeys(leaves))


def print_error(exc: BaseException, *, debug: bool) -> None:
    if debug:
        rendered = "".join(traceback.format_exception(exc))
        sys.stderr.write(sanitize_terminal_text(rendered, multiline=True))
    else:
        print(
            "Fehler: "
            + sanitize_terminal_text(exception_details(exc), multiline=True)
        )


async def _inspect_mcp_tool(
    *,
    server: McpServerConfig,
    tool_name: str,
    workspace: Path,
    config_file: Path,
    admin_config: AdminConfig,
    workspace_access: str | None = None,
) -> McpToolInspection:
    if getattr(server, "built_in", False):
        raise ValueError("Built-in MCP tools cannot be granted permanent admin auto-approvals.")
    native_tool_name = tool_name.strip()
    exposed_prefix = f"{server.name}__"
    if native_tool_name.startswith(exposed_prefix):
        native_tool_name = native_tool_name[len(exposed_prefix):]
    if not native_tool_name:
        raise ValueError("Toolname darf nicht leer sein.")
    trusted_profile = next(
        (
            item
            for item in admin_config.mcp.trusted_servers
            if item.name == server.name and item.transport == server.transport
        ),
        None,
    )
    inspection_workspace_access = normalize_workspace_access(workspace_access)
    required_workspace_access = (
        trusted_profile.required_workspace_access
        if trusted_profile is not None
        else "none"
    )
    if not workspace_access_allows(
        inspection_workspace_access,
        required_workspace_access,
    ):
        required_flag = (
            "--with-os-write"
            if required_workspace_access == "write"
            else "--with-os-read"
        )
        raise PermissionError(
            f"MCP server {server.name!r} requires at least "
            f"workspace_access={required_workspace_access!r}. "
            f"Explicitly grant access for this admin command with "
            f"{required_flag}."
        )
    agent = CliAgent(
        workspace,
        _InspectionModel(),
        (server,),
        config_file=config_file,
        network=admin_config.network,
        mcp_policy=admin_config.mcp,
        workspace_access=inspection_workspace_access,
    )
    async with agent:
        exposed_name = f"{server.name}__{native_tool_name}"
        tool_metadata = next((tool for tool in agent._server_tools.get(server.name, ()) if tool.get("function", {}).get("name") == exposed_name), None)
        if tool_metadata is None:
            available = [tool.get("function", {}).get("name", "") for tool in agent._server_tools.get(server.name, ())]
            raise ValueError(f"MCP server {server.name!r} does not offer tool {native_tool_name!r}. Available tools: {', '.join(name for name in available if name) or '(none)'}")
        function = tool_metadata.get("function", {})
        schema = function.get("parameters", {})
        description = str(function.get("description") or "")
        contract = tool_contract_fingerprint(native_tool_name, schema, description)
        effective_server = getattr(agent, "_server_configs", {}).get(server.name, server)
        trusted = next((item for item in admin_config.mcp.trusted_servers if agent._trusted_server_matches(effective_server, item)), None)
        existing = None
        if trusted is not None:
            existing_approval = next((approval for approval in trusted.auto_approve_tools if approval.name == native_tool_name), None)
            if existing_approval is not None:
                existing = existing_approval.contract_sha256
        return McpToolInspection(server_name=effective_server.name, transport=effective_server.transport, tool_name=native_tool_name, description=description, input_schema=schema, contract_sha256=contract, trusted_server_found=trusted is not None, existing_contract_sha256=existing)


def _render_tool_approval_fragment(inspection: McpToolInspection) -> str:
    return "\n".join(["# Insert under the matching [[mcp.trusted_servers]] entry:", "[[mcp.trusted_servers.auto_approve_tools]]", f"name = {json.dumps(inspection.tool_name, ensure_ascii=False)}", f"contract_sha256 = {json.dumps(inspection.contract_sha256)}"])


def _config_pairs(values: Any) -> tuple[tuple[str, str], ...]:
    if isinstance(values, dict):
        return tuple(sorted((str(key), str(value)) for key, value in values.items()))
    return tuple(sorted((str(key), str(value)) for key, value in (values or ())))


def _render_inline_toml_table(values: Any, *, redact_values: bool = False) -> str:
    pairs = _config_pairs(values)
    return "{ " + ", ".join(
        f"{json.dumps(key, ensure_ascii=False)} = {json.dumps(REDACTED_CONFIG_VALUE if redact_values else value, ensure_ascii=False)}"
        for key, value in pairs
    ) + " }"


def _render_trusted_server_fragment(server: Any) -> str:
    name = str(server.name)
    transport = str(server.transport)
    lines = [
        "[[mcp.trusted_servers]]",
        f"name = {json.dumps(name, ensure_ascii=False)}",
        f"transport = {json.dumps(transport, ensure_ascii=False)}",
    ]
    bearer_token_env = None
    if transport == "streamable_http":
        url = getattr(server, "url", None)
        if url:
            lines.append(f"url = {json.dumps(str(url), ensure_ascii=False)}")
        headers = getattr(server, "headers", None)
        if headers:
            lines.append("# Header values are omitted for security reasons; copy values from the existing configuration.")
            lines.append(f"headers = {_render_inline_toml_table(headers, redact_values=True)}")
        bearer_token_env = getattr(server, "bearer_token_env", None)
    elif transport == "stdio":
        command = getattr(server, "command", None)
        if command:
            lines.append(f"command = {json.dumps(str(command), ensure_ascii=False)}")
        args = tuple(str(value) for value in (getattr(server, "args", ()) or ()))
        if args:
            lines.append("args = [" + ", ".join(json.dumps(value, ensure_ascii=False) for value in args) + "]")
        required_workspace_access = str(
            getattr(server, "required_workspace_access", "none")
        )
        lines.append(
            "required_workspace_access = "
            + json.dumps(required_workspace_access, ensure_ascii=False)
        )
        env = getattr(server, "env", None)
        if env:
            lines.append("# Environment values are omitted for security reasons; copy values from the existing admin configuration.")
            lines.append(f"env = {_render_inline_toml_table(env, redact_values=True)}")
    lines.append(f"trust_instructions = {'true' if bool(getattr(server, 'trust_instructions', False)) else 'false'}")
    if bearer_token_env:
        lines.extend(
            [
                "",
                "[mcp.trusted_servers.from_env.authentication]",
                f"bearer = {json.dumps(str(bearer_token_env), ensure_ascii=False)}",
            ]
        )
    return "\n".join(lines)


async def run_admin(args: argparse.Namespace) -> None:
    workspace = args.workspace.expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError(f"Arbeitsordner existiert nicht: {workspace}")
    config = load_config(args.config, workspace=workspace)
    admin_config = load_admin_config()
    server = next((item for item in config.mcp_servers if item.name == args.server), None)
    if server is None:
        raise ValueError(f"MCP-Server {args.server!r} ist in der effektiven Benutzer-/Projektkonfiguration nicht definiert.")
    config_file = args.config or default_config_file()
    inspection = await _inspect_mcp_tool(
        server=server,
        tool_name=args.tool,
        workspace=workspace,
        config_file=config_file,
        admin_config=admin_config,
        workspace_access=getattr(args, "os_access", None),
    )
    print(
        "MCP-Server: "
        + sanitize_terminal_text(
            inspection.server_name,
            multiline=False,
            escape_invisible_formatting=True,
            escape_literal_backslashes=True,
        )
        + " ("
        + sanitize_terminal_text(
            inspection.transport,
            multiline=False,
            escape_invisible_formatting=True,
            escape_literal_backslashes=True,
        )
        + ")"
    )
    print(
        "Tool: "
        + sanitize_terminal_text(
            inspection.tool_name,
            multiline=False,
            escape_invisible_formatting=True,
            escape_literal_backslashes=True,
        )
    )
    if inspection.description:
        print(
            "Beschreibung: "
            + sanitize_terminal_text(
                inspection.description,
                multiline=True,
                escape_invisible_formatting=True,
                escape_literal_backslashes=True,
            )
        )
    print(f"Contract: {inspection.contract_sha256}")
    print("Input-Schema:")
    print(
        sanitize_terminal_text(
            json.dumps(
                inspection.input_schema,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            ),
            multiline=True,
            escape_invisible_formatting=True,
        )
    )
    if args.admin_command == "inspect-tool":
        return
    if args.update:
        if not inspection.trusted_server_found:
            raise ValueError("--update requires an identity-matching [[mcp.trusted_servers]] entry in machine-wide admin policy.")
        if inspection.existing_contract_sha256 is None:
            raise ValueError("--update requires an existing pinned auto-approval for this tool.")
        print(f"Previous contract: {inspection.existing_contract_sha256}")
        if inspection.existing_contract_sha256 == inspection.contract_sha256:
            print("The tool contract is unchanged.")
        else:
            print("The tool contract has changed. Review its description and schema before approving it again.")
    elif not inspection.trusted_server_found:
        print("Note: The current admin policy has no identity-matching [[mcp.trusted_servers]] entry. The following contract can be prepared but takes effect only with a matching administrative server identity.")
    trusted_server = next(
        (
            item
            for item in admin_config.mcp.trusted_servers
            if item.name == inspection.server_name and item.transport == inspection.transport
        ),
        None,
    )
    fragment_server = trusted_server if inspection.trusted_server_found and trusted_server is not None else server
    print("\nThe admin configuration was NOT modified.")
    print("Review the tool, description and schema, then manually copy the following blocks into admin policy only if you explicitly approve them.")
    print("\nAdmin configuration path:")
    print(_status_text(default_admin_config_file()))
    print("\nExample trusted-server entry:")
    print(
        sanitize_terminal_text(
            _render_trusted_server_fragment(fragment_server),
            multiline=True,
            escape_invisible_formatting=True,
        )
    )
    print("\nAuto-approval for this tool:")
    print(
        sanitize_terminal_text(
            _render_tool_approval_fragment(inspection),
            multiline=True,
            escape_invisible_formatting=True,
        )
    )


async def run(args: argparse.Namespace) -> None:
    if getattr(args, "web_ui_port", None) is not None and not getattr(args, "with_web_ui", False):
        raise ValueError("--web-ui-port requires --with-web-ui.")
    debug_name = getattr(args, "debug_name", None)
    if debug_name is not None and getattr(args, "with_web_ui", False):
        raise ValueError("--debug-name is only supported by the terminal CLI, not --with-web-ui.")
    workspace = args.workspace.expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError(f"Arbeitsordner existiert nicht: {workspace}")
    project_file = workspace / ".cli-agent" / "project.toml"
    project_config_active = project_file.exists() or project_file.is_symlink()
    config = (
        load_config(args.config, workspace=workspace)
        if project_config_active
        else load_config(args.config)
    )
    admin_config: AdminConfig = load_admin_config()
    if debug_name is not None:
        require_debug_export(debug_name, admin_config)
    config = effective_debug_config(config, admin_config, requested=getattr(args, "debug_trace", False))
    config = apply_model_cli_override(config, model=args.model)
    from cli_agent.settings.project_config import read_project_system_prompt
    project_system_prompt = read_project_system_prompt(
        workspace, getattr(config.agent, "system_prompt", None)
    )

    excluded_paths = tuple(getattr(args, "exclude_path", ()) or ())
    if excluded_paths and args.os_access not in {"read", "write"}:
        raise ValueError(
            "--exclude-path requires --with-os-read or --with-os-write."
        )
    resolved_excluded_paths = resolve_excluded_paths(workspace, excluded_paths)
    config = apply_workspace_access_override(
        config,
        workspace_access=args.os_access,
        excluded_paths=resolved_excluded_paths,
    )
    config = apply_data_override(
        config,
        enabled=bool(getattr(args, "with_data", False)),
        workspace_access=args.os_access,
        excluded_paths=resolved_excluded_paths,
    )
    config = apply_named_mcp_overrides(
        config,
        admin_config=admin_config,
        server_names=getattr(args, "with_mcp", ()) or (),
        workspace_access=args.os_access,
        workspace=workspace,
    )

    prompt_file_arg = getattr(args, "prompt_file", None)
    if prompt_file_arg is not None and args.prompt:
        raise ValueError("--prompt-file darf nicht zusammen mit einem positional Prompt verwendet werden.")

    file_contexts, prompt_file, output_target = prepare_file_options(
        workspace,
        context_files=tuple(getattr(args, "context_files", ()) or ()),
        prompt_file=prompt_file_arg,
        output=getattr(args, "output", None),
        overwrite_output=bool(getattr(args, "overwrite_output", False)),
    )
    if output_target is None and debug_name is None and getattr(args, "ai_label", None) is not None:
        raise ValueError("--ai-label requires --output or --debug-name.")
    if output_target is None and debug_name is None and getattr(args, "ai_label_position", None) is not None:
        raise ValueError("--ai-label-position requires --output or --debug-name.")
    if output_target is not None:
        from cli_agent.settings.output_labels import effective_mode, effective_position
        mode = effective_mode(getattr(config, "output_ai_label", "none"),
                              getattr(admin_config, "minimum_output_ai_label", "none"), getattr(args, "ai_label", None))
        position = effective_position(getattr(config, "output_ai_label_position", "end"), getattr(args, "ai_label_position", None))
        output_target.configure_ai_label(workspace, mode=mode, model=config.model.model,
            position=position,
            provider=config.model.provider, response_format=getattr(args, "response_format", "text"),
            protected_paths=(*(item.source_path for item in file_contexts),
                             *((prompt_file.source_path,) if prompt_file is not None else ())))
        if output_target.label_protected_paths:
            config = apply_workspace_access_override(config, workspace_access=args.os_access,
                excluded_paths=resolved_excluded_paths, mutation_protected_paths=output_target.label_protected_paths)
            config = apply_data_override(config, enabled=bool(getattr(args, "with_data", False)),
                workspace_access=args.os_access, excluded_paths=resolved_excluded_paths,
                mutation_protected_paths=output_target.label_protected_paths)
    raw_variables = tuple(getattr(args, "var", ()) or ())
    if raw_variables and prompt_file is None:
        raise ValueError("--var ist nur zusammen mit --prompt-file erlaubt.")

    if prompt_file is not None:
        template = PromptTemplate.parse(prompt_file.content)
        variable_values = parse_variable_assignments(raw_variables)
        unknown_variables = sorted(set(variable_values) - set(template.variables))
        if unknown_variables:
            raise ValueError(
                "Mit --var gesetzte Variable(n) kommen im Prompt-Template nicht vor: "
                + ", ".join(unknown_variables)
            )

        missing_variables = [
            name for name in template.variables if name not in variable_values
        ]
        if missing_variables and not sys.stdin.isatty():
            raise ValueError(
                "Prompt template requires interactive variable values, but stdin "
                "is not a TTY. Missing: "
                + ", ".join(missing_variables)
            )
        for name in missing_variables:
            variable_values[name] = await asyncio.to_thread(
                input,
                f"Value for prompt variable {name}: ",
            )
        one_shot_prompt = template.render(variable_values)
        if not one_shot_prompt or one_shot_prompt.isspace():
            raise ValueError(
                "Gerenderter Prompt darf nicht leer sein oder nur aus Leerraum bestehen."
            )
    else:
        one_shot_prompt = " ".join(args.prompt) if args.prompt else None

    print(_status_text(f"Arbeitsordner: {workspace}"))
    print(_status_text(f"Admin-Policy: {default_admin_config_file()}"))
    if project_config_active:
        print(_status_text(f"Projekt-Konfiguration: {project_file} (geladen)"))
    print(
        _status_text(
            "MCP-Server: "
            + (", ".join(server.name for server in config.mcp_servers) or "(none)")
        )
    )
    selected_skills = tuple(dict.fromkeys(getattr(args, "skill", ()) or ()))
    if selected_skills:
        skill_status = ", ".join(selected_skills) + " (Startauswahl)"
    elif getattr(getattr(config, "skills", None), "enabled", False):
        skill_status = "(automatische Auswahl)"
    else:
        skill_status = "(deaktiviert)"
    print(_status_text(f"Skills: {skill_status}"))
    print(
        _status_text(
            f"Modell: {config.model.model} "
            f"({config.model.provider}, {config.model.base_url})"
        )
    )
    if config.logging.enabled:
        print(_status_text(f"Logdatei: {process_log_file(config.logging.file)}"))
    if getattr(config.logging, "debug_trace", False):
        print(_status_text("WARNING: Debug trace enabled. Sensitive contents are recorded under .cli-agent/traces/."))
    if debug_name is not None:
        print(_status_text(f"WARNING: Sensitive debug export: {workspace / '.cli-agent' / 'debug' / debug_name}"))
    if config.okf:
        print(_status_text(f"OKF-Repository: {config.okf.repository}"))
    for file_context in file_contexts:
        print(
            _status_text(
                f"Context-Datei: {file_context.relative_path} "
                f"({len(file_context.content)} Zeichen)"
            )
        )
    if prompt_file is not None:
        print(
            _status_text(
                f"Prompt-Datei: {prompt_file.relative_path} "
                f"({len(prompt_file.content)} Zeichen)"
            )
        )
    if output_target is not None:
        print(_status_text(f"Output-Datei: {output_target.path}"))

    web_ui = bool(getattr(args, "with_web_ui", False))
    if web_ui:
        from cli_agent.interfaces.web_ui import ensure_web_ui_available
        ensure_web_ui_available()
    approval_callback = build_approval_callback(
        getattr(args, "approve_tool", ())
    )

    if web_ui and one_shot_prompt is not None:
        raise ValueError(
            "--with-web-ui is only available for interactive mode without a positional "
            "prompt or --prompt-file."
        )

    if web_ui:
        from cli_agent.interfaces.web_ui_api import run_web_ui_via_api
        await run_web_ui_via_api(
            args=args,
            config=config,
            admin_config=admin_config,
            workspace=workspace,
            system_prompt=project_system_prompt,
            file_contexts=file_contexts,
            output_target=output_target,
            excluded_paths=resolved_excluded_paths,
        )
        return

    if one_shot_prompt is not None:
        result = await run_once(
            OneShotRunOptions(
                workspace=workspace,
                prompt=one_shot_prompt,
                debug_trace=getattr(args, "debug_trace", False),
                debug_name=debug_name,
                config_file=args.config,
                model=args.model,
                workspace_access=args.os_access,
                with_data=bool(getattr(args, "with_data", False)),
                with_mcp=tuple(getattr(args, "with_mcp", ()) or ()),
                response_format=getattr(args, "response_format", "text"),
                add_web_context=tuple(getattr(args, "add_web_context", ()) or ()),
                approval_callback=approval_callback,
                user_message_callback=_show_mcp_user_message,
                initial_skills=tuple(getattr(args, "skill", ()) or ()),
                prepared_file_contexts=file_contexts,
                prepared_output_target=output_target,
                ai_label=getattr(args, "ai_label", None),
                ai_label_position=getattr(args, "ai_label_position", None),
                excluded_paths=tuple(getattr(args, "exclude_path", ()) or ()),
            ),
            dependencies=ExecutionDependencies(
                load_config=load_config,
                load_admin_config=load_admin_config,
                configure_logging=configure_logging,
                create_model_client=create_model_client,
                agent_type=WebContextCliAgent,
            ),
        )
        for status in result.web_context_statuses:
            print(sanitize_terminal_text(status, multiline=True))
        print(sanitize_terminal_text(result.answer, multiline=True))
        print(result.usage)
        return

    configure_logging(config.logging)
    from cli_agent.platform.telemetry import configure_telemetry, effective_telemetry
    telemetry_config = effective_telemetry(config.telemetry, admin_config)
    configure_telemetry(telemetry_config)
    model_client = create_model_client(
        config.model,
        network=admin_config.network,
        credential_rules=admin_config.model_credentials,
    )
    # Productive cutover: validate the configured tool names and create
    # the native session. The legacy agent below remains only for the
    # transition path and is not the productive configuration.
    agent = WebContextCliAgent(
        workspace,
        model_client,
        config.mcp_servers,
        **vision_agent_options(config),
        logging_config=config.logging,
        agent_timezone=config.agent.timezone,
        mcp_tool_timeout=config.agent.mcp_tool_timeout,
        planning_enabled=config.agent.planning_enabled,
        max_planning_tool_calls=config.agent.max_planning_tool_calls,
        max_additional_knowledge_calls=config.agent.max_additional_knowledge_calls,
        system_prompt=project_system_prompt,
        **agent_role_options(workspace, config.agent),
        evidence_enabled=config.agent.evidence_enabled,
        **({"evidence_validation_enabled": True} if config.agent.evidence_validation_enabled else {}),
        sub_runs_enabled=config.agent.sub_runs_enabled,
        config_file=args.config or default_config_file(),
        network=admin_config.network,
        web_providers=admin_config.web.providers,
        mcp_policy=admin_config.mcp,
        **({"a2a_agents": config.a2a_agents, "a2a_credentials": admin_config.a2a_credentials}
           if getattr(config, "a2a_agents", ()) else {}),
        approval_callback=approval_callback,
        user_message_callback=_show_mcp_user_message,
        **knowledge_agent_options(config),
        model_credential_rules=admin_config.model_credentials,
        file_contexts=file_contexts,
        response_format=getattr(args, "response_format", "text"),
        workspace_access=args.os_access,
        **({"sandbox_policy": admin_config.sandbox} if getattr(getattr(admin_config, "sandbox", None), "enabled", False) else {}),
        **({"skills": config.skills, "initial_skills": tuple(getattr(args, "skill", ()) or ())}
           if config.skills.enabled or getattr(args, "skill", ()) else {}),
    )
    agent.telemetry_config = telemetry_config
    from cli_agent.security.audit import initialize_security_audit

    initialize_security_audit(agent, admin_config)
    debug_export = (
        DebugExport(workspace, debug_name, replace(config, telemetry=telemetry_config), admin_config,
                    response_format=getattr(args, "response_format", "text"),
                    ai_label=getattr(args, "ai_label", None),
                    ai_label_position=getattr(args, "ai_label_position", None))
        if debug_name is not None else None
    )
    last_answer = None

    async with (debug_export.session(agent) if debug_export is not None else agent):
        for url in getattr(args, "add_web_context", ()):
            status = await agent.ask(f"add_web_context {url}")
            print(sanitize_terminal_text(status, multiline=True))

        print("Interactive mode; 'enable <server>' and 'disable <server>' control MCP servers, 'add_web_context <url>' loads web context, 'clear_web_context' removes it, 'tokens' shows usage for the latest agent run, and 'exit' or 'quit' ends the session.")
        while True:
            try:
                prompt = input("\n> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if prompt.lower() in {"exit", "quit"}:
                break
            if not prompt:
                continue
            regular_prompt = not is_local_agent_command(prompt)
            if regular_prompt:
                last_answer = None
            try:
                answer = await agent.ask(prompt)
                print(sanitize_terminal_text(answer, multiline=True))
                if regular_prompt:
                    last_answer = answer
                    if output_target is not None:
                        output_target.write_text(answer)
            except Exception as exc:
                print_error(exc, debug=args.debug)
    if debug_export is not None and last_answer is not None:
        debug_export.write_result(last_answer)


def main() -> None:
    raw_args = sys.argv[1:]
    try:
        if raw_args and raw_args[0] == "admin":
            args = build_admin_parser().parse_args(raw_args[1:])
            asyncio.run(run_admin(args))
        else:
            args = build_parser().parse_args(raw_args)
            asyncio.run(run(args))
    except Exception as exc:
        debug = bool(getattr(locals().get("args", None), "debug", False))
        print_error(exc, debug=debug)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
