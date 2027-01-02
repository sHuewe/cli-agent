# API-backed variant of the existing Web-UI JavaScript.
# The browser talks only to the Starlette API endpoints and never to agent.ask().
from importlib.resources import files
from cli_agent.settings.config import knowledge_agent_options, vision_agent_options
from cli_agent.settings.project_config import agent_role_options

# Packaged browser code; keep the module-level API_APP_JS contract for callers.
API_APP_JS = files("cli_agent.interfaces").joinpath("static", "app.js").read_text(encoding="utf-8")
API_I18N_JS = files("cli_agent.interfaces").joinpath("static", "i18n.js").read_text(encoding="utf-8")


def _bind_web_ui_socket(sock, host: str, port: int) -> None:
    import os
    import socket

    # POSIX permits reusing a port with connections in TIME_WAIT without
    # sharing an active listening socket. Windows SO_REUSEADDR has different
    # semantics and can permit overlapping binds, so retain its default.
    if os.name == "posix":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    sock.setblocking(False)


async def run_web_ui_via_api(
    *,
    args,
    config,
    admin_config,
    workspace,
    file_contexts,
    output_target,
    excluded_paths,
    system_prompt=None,
):
    """Keep cli-agent --with-web-ui a one-command localhost launch.

    Uvicorn and the session worker run in one process. All agent operations
    execute on the AgentSession worker task, including MCP enter/exit.
    """
    import asyncio
    import secrets
    import socket
    import webbrowser

    import uvicorn

    from cli_agent.interfaces.agent_api import API_HOST, AgentApiService, create_app
    from cli_agent.interfaces.session_persistence import SessionPersistence
    from cli_agent.interfaces.cli import build_preapproval_callback
    from cli_agent.settings.config import McpServerConfig, SkillsConfig, TelemetryConfig, default_config_file
    from cli_agent.platform.telemetry import configure_telemetry, effective_telemetry
    from cli_agent.context.file_context import ContextFileCliAgent
    from cli_agent.models.model_factory import create_model_client
    from cli_agent.platform.logging_setup import configure_logging
    from cli_agent.platform.os_operations import Workspace
    from cli_agent.interfaces.terminal_output import sanitize_terminal_text

    configure_logging(config.logging)
    from cli_agent.settings.debug_policy import effective_trace_logging
    logging_config = effective_trace_logging(config.logging, admin_config, requested=getattr(args, "debug_trace", False))
    # Use the same opt-in telemetry configuration as CLI/API sessions.
    # The worker's agent.ask() establishes its own isolated telemetry scope.
    telemetry_config = effective_telemetry(
        getattr(config, "telemetry", TelemetryConfig()), admin_config,
    )
    configure_telemetry(telemetry_config)
    from cli_agent.settings.project_config import read_project_ui_template
    from cli_agent.interfaces.web_ui import render_index_html
    project_template = read_project_ui_template(
        workspace, getattr(getattr(config, "ui", None), "template", None),
    )
    # Validate custom layouts before entering the API server.
    rendered_ui = render_index_html(getattr(config, "ui", None), project_template=project_template)
    from cli_agent.settings.project_config import read_project_ui_stylesheets
    project_stylesheets = read_project_ui_stylesheets(
        workspace, getattr(getattr(config, "ui", None), "stylesheets", ()),
    )
    from cli_agent.settings.project_config import read_project_ui_icon
    project_icon = read_project_ui_icon(
        workspace, getattr(getattr(config, "ui", None), "icon", None),
    )
    config_file = (args.config or default_config_file()).expanduser().resolve()
    exclusions = tuple(excluded_paths)
    preview_workspace = (
        Workspace.from_directory(
            workspace,
            McpServerConfig(name="os", config={"allow_write_files": True}),
            protected_paths=(config_file, *exclusions),
            mutation_protected_paths=tuple(
                [item.source_path for item in file_contexts]
                + list(getattr(output_target, "label_protected_paths", ()))
            ),
        )
        if args.os_access == "write" else None
    )

    skills = getattr(config, "skills", SkillsConfig())
    initial_skills = tuple(getattr(args, "skill", ()) or ())

    def factory(session):
        client = create_model_client(
            config.model, network=admin_config.network,
            credential_rules=admin_config.model_credentials,
        )
        agent = ContextFileCliAgent(
            workspace, client, config.mcp_servers,
            **vision_agent_options(config),
            logging_config=logging_config,
            agent_timezone=config.agent.timezone,
            mcp_tool_timeout=config.agent.mcp_tool_timeout,
            planning_enabled=config.agent.planning_enabled,
            max_planning_tool_calls=config.agent.max_planning_tool_calls,
            max_additional_knowledge_calls=config.agent.max_additional_knowledge_calls,
            system_prompt=system_prompt,
            **agent_role_options(workspace, config.agent),
            evidence_enabled=config.agent.evidence_enabled,
            evidence_validation_enabled=config.agent.evidence_validation_enabled,
            sub_runs_enabled=config.agent.sub_runs_enabled,
            config_file=config_file,
            network=admin_config.network,
            web_providers=admin_config.web.providers,
            mcp_policy=admin_config.mcp,
            **({"a2a_agents": config.a2a_agents, "a2a_credentials": admin_config.a2a_credentials}
               if getattr(config, "a2a_agents", ()) else {}),
            approval_callback=build_preapproval_callback(
                getattr(args, "approve_tool", ()) or (),
                fallback=session.approve,
            ),
            user_message_callback=session.broker.show_mcp_user_message,
            **knowledge_agent_options(config),
            model_credential_rules=admin_config.model_credentials,
            file_contexts=tuple(file_contexts),
            response_format=getattr(args, "response_format", "text"),
            workspace_access=args.os_access,
            **({"sandbox_policy": admin_config.sandbox} if getattr(getattr(admin_config, "sandbox", None), "enabled", False) else {}),
            **({"skills": skills, "initial_skills": initial_skills}
               if skills.enabled or initial_skills else {}),
        )
        agent.telemetry_config = telemetry_config
        from cli_agent.security.audit import initialize_security_audit

        initialize_security_audit(agent, admin_config)
        agent.event_callback = session.on_agent_event
        session.broker.set_event_sender(session._send_user_message)
        return agent

    service = AgentApiService(
        factory,
        approval_workspace=preview_workspace,
        session_storage=SessionPersistence(workspace),
        vision_enabled=bool(getattr(getattr(config, "vision", None), "enabled", False)),
        output_target=output_target,
        debug_errors=bool(getattr(args, 'debug', False)),
        initial_commands=tuple(
            f"add_web_context {url}"
            for url in getattr(args, "add_web_context", ()) or ()
        ),
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        requested_port = getattr(args, "web_ui_port", None)
        _bind_web_ui_socket(sock, API_HOST, 0 if requested_port is None else requested_port)
        port = int(sock.getsockname()[1])
        origin = f"http://{API_HOST}:{port}"
        session = await service.create()
        from cli_agent.interfaces.web_ui_sessions import BrowserSessionRegistry
        registry = BrowserSessionRegistry(service, session.id)
        browser_token = secrets.token_urlsafe(32)
        ui = {
            "registry": registry,
            "token": browser_token,
            "origin": origin,
            "session_id": session.id,
            "ui_config": getattr(config, "ui", None),
            "rendered_ui": rendered_ui,
            "ui_stylesheets": project_stylesheets,
            "ui_icon_asset": project_icon,
            "info": {
                "workspace": str(workspace),
                "model": config.model.model,
                "mcp_servers": [item.name for item in config.mcp_servers],
            },
        }
        app = create_app(service, ui=ui)
        server = uvicorn.Server(uvicorn.Config(
            app, host=API_HOST, port=port,
            log_level="warning", access_log=False,
            proxy_headers=False, server_header=False,
        ))
        ui["shutdown"] = lambda: setattr(server, "should_exit", True)
        print(sanitize_terminal_text(
            f"Web-UI: {origin}/ (nur localhost)",
            multiline=False, escape_invisible_formatting=True,
        ))
        print("Web-UI Access Token:", browser_token)
        print("Zum Beenden des Servers Strg+C im Terminal verwenden.")
        server_task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started and not server_task.done():
            await asyncio.sleep(0.01)
        if server_task.done():
            await server_task
            return
        await asyncio.to_thread(webbrowser.open, f"{origin}/#token={browser_token}", new=2)
        await server_task
    finally:
        await service.shutdown()
        sock.close()
