"""Fluent, instance-local SDK configuration. No global policy is consulted by default."""
from __future__ import annotations

from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic_ai import Agent as NativeAgent
    from cli_agent.sdk.phases import (PlanningDependencies, PlanningOutput, KnowledgeDependencies, KnowledgeOutput, MainDependencies, ImageExtractionDependencies, EvidenceValidationDependencies, EvidenceValidationOutput, SubAgentDependencies, SubAgentOutput)

from cli_agent.settings.admin_config import (
    AdminConfig, McpPolicy, WebPolicy, load_admin_config,
    _trusted_server, _model_credential_rule, _web_provider,
    ModelCredentialRule, TrustedMcpServer, WebProviderConfig,
)
from cli_agent.settings.config import (
    AppConfig, ModelConfig, McpServerConfig, KnowledgeConfig, load_config, default_config_file,
    _model_config, _model_retry_config, _mcp_server_config, _agent_config, _vision_config,
)
from cli_agent.settings.a2a_config import A2AAgentConfig, A2ACredential, validate_a2a_credentials
from cli_agent.evidence.compaction import parse_evidence_compaction


def _host_list(values: Any, key: str) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)) or any(
        not isinstance(x, str) or not x.strip() or "://" in x or "/" in x
        for x in values
    ):
        raise ValueError(f"{key} requires a list of hostnames without scheme/path.")
    normalized = tuple(x.strip().lower().rstrip(".") for x in values)
    if any(not x for x in normalized) or len(set(normalized)) != len(normalized):
        raise ValueError(f"{key} contains empty or duplicate hostnames.")
    return normalized


def _admin_overrides(policy: AdminConfig, overrides: dict[str, Any]) -> AdminConfig:
    allowed = {"model_allowed_hosts", "mcp_allowed_hosts", "web_allowed_hosts",
               "model_credentials", "trusted_servers", "web_providers", "telemetry_enabled", "allow_debug_trace",
               "a2a_allowed_hosts", "a2a_credentials"}
    unknown = set(overrides) - allowed
    if unknown:
        raise TypeError(f"Unbekannte Admin-Optionen: {sorted(unknown)}")
    net = {
        k: _host_list(v, k)
        for k, v in overrides.items() if k.endswith("_allowed_hosts")
    }
    result = replace(policy, network=replace(policy.network, **net))
    if "allow_debug_trace" in overrides:
        enabled = overrides["allow_debug_trace"]
        if type(enabled) is not bool:
            raise ValueError("allow_debug_trace must be a boolean.")
        result = replace(result, allow_debug_trace=enabled)
    if "telemetry_enabled" in overrides:
        enabled = overrides["telemetry_enabled"]
        if type(enabled) is not bool:
            raise ValueError("telemetry_enabled must be a boolean.")
        result = replace(result, telemetry_enabled=enabled)
    if "model_credentials" in overrides:
        credentials = overrides["model_credentials"]
        if not isinstance(credentials, (tuple, list)) or not all(
            isinstance(x, ModelCredentialRule) for x in credentials
        ):
            raise TypeError("model_credentials requires ModelCredentialRule objects.")
        result = replace(result, model_credentials=tuple(credentials))
    if "trusted_servers" in overrides:
        servers = overrides["trusted_servers"]
        if not isinstance(servers, (tuple, list)) or not all(
            isinstance(x, TrustedMcpServer) for x in servers
        ):
            raise TypeError("trusted_servers requires TrustedMcpServer objects.")
        result = replace(result, mcp=McpPolicy(tuple(servers)))
    if "web_providers" in overrides:
        providers = overrides["web_providers"]
        if not isinstance(providers, (tuple, list)) or not all(
            isinstance(x, WebProviderConfig) for x in providers
        ):
            raise TypeError("web_providers requires WebProviderConfig objects.")
        result = replace(result, web=WebPolicy(tuple(providers)))
    if "a2a_credentials" in overrides:
        agents = overrides["a2a_credentials"]
        if not isinstance(agents, (tuple, list)) or not all(isinstance(a, A2ACredential) for a in agents):
            raise TypeError("Admin a2a_credentials requires A2ACredential objects.")
        result = replace(result, a2a_credentials=tuple(agents))
    validate_a2a_credentials(result.a2a_credentials, result.network)
    for index, rule in enumerate(result.model_credentials):
        definition = asdict(rule)
        # TOML provides lists; frozen dataclass fields intentionally use tuples.
        definition["allowed_api_key_envs"] = list(rule.allowed_api_key_envs)
        if _model_credential_rule(definition, index) != rule:
            raise ValueError("Invalid model_credentials configuration.")
        if rule.host not in result.network.model_allowed_hosts:
            raise ValueError("Credential-Host muss in model_allowed_hosts enthalten sein.")
    for index, provider in enumerate(result.web.providers):
        if _web_provider({"type": provider.provider_type, "base_url": provider.base_url,
                          "token_env": provider.token_env}, index) != provider:
            raise ValueError("Invalid web_providers configuration.")
        from urllib.parse import urlsplit
        if urlsplit(provider.base_url).hostname not in result.network.web_allowed_hosts:
            raise ValueError("Web-Provider-Host muss in web_allowed_hosts enthalten sein.")
    for index, server in enumerate(result.mcp.trusted_servers):
        # Revalidate against the actual admin policy schema, not the
        # internal dataclass representation. Transport-specific fields and
        # the bearer environment name have different serialized forms.
        definition = {
            "name": server.name,
            "transport": server.transport,
            "auto_approve_tools": [asdict(approval) for approval in server.auto_approve_tools],
            "trust_instructions": server.trust_instructions,
            "required_workspace_access": server.required_workspace_access,
        }
        if server.transport == "stdio":
            definition.update(command=server.command, args=list(server.args), env=dict(server.env))
        elif server.transport == "streamable_http":
            definition.update(url=server.url, headers=dict(server.headers))
            if server.bearer_token_env is not None:
                definition["from_env"] = {
                    "authentication": {"bearer": server.bearer_token_env}
                }
        # The equality check also rejects non-default fields belonging to
        # the other transport, rather than silently dropping them.
        if _trusted_server(definition, index) != server:
            raise ValueError("Invalid trusted_servers configuration.")
    return result


_PROJECT_OPTIONS = {
    "model", "provider", "base_url", "api_key_env", "timeout", "headers",
    "context_length", "retry", "vision", "timezone", "system_prompt", "evidence_enabled", "sub_runs_enabled", "evidence_validation_enabled", "evidence_compaction", "mcp_tool_timeout", "planning_enabled", "max_planning_tool_calls", "mcp_servers", "okf", "knowledge_vector", "knowledge",
    "logging", "max_pdf_pages", "a2a_agents",
    "planning_output_mode", "knowledge_output_mode", "sub_run_output_mode",
    "main_tool_deferring", "main_always_visible_tools",
    "sub_run_tool_deferring", "sub_run_always_visible_tools",
}
_RUN_OPTIONS = {
    "workspace", "workspace_access", "with_data", "with_mcp",
    "tool_allowlist", "max_tool_calls", "max_additional_knowledge_calls",
    "response_format", "context_files", "excluded_paths",
    "mutation_protected_paths", "retry_policy", "approval_callback",
    "user_message_callback", "add_web_context", "trace_step",
}


class AgentBuilder:
    """Build a persistent Agent from independent admin and project settings.

    No with_admin_config: localhost-only AdminConfig() regardless of system file.
    with_admin_config(): explicitly read system policy.
    with_admin_config(path=...): read selected admin file.
    with_admin_config(overrides...): start from strict defaults, no file.
    """

    def __init__(self) -> None:
        self._admin: AdminConfig = AdminConfig()
        self._project: AppConfig = AppConfig()
        self._project_path: Path | None = None
        self._run_options: dict[str, Any] = {}
        self._event_callback = None
        self._python_tools = []
        self._phase_agents: dict[str, Any] = {}
        self._knowledge_trace_include_content: bool | None = None
        self._system_prompt_override: str | None = None
        self._tool_trace_include_arguments = False
        self._tool_trace_redact_keys: tuple[str, ...] = ()

    def with_admin_config(self, *, path: str | Path | None = None, **overrides: Any) -> AgentBuilder:
        if path is not None:
            policy = load_admin_config(Path(path))
            if not Path(path).expanduser().exists():
                raise FileNotFoundError(path)
        elif not overrides:
            policy = load_admin_config()
        else:
            policy = AdminConfig()
        self._admin = _admin_overrides(policy, overrides)
        return self

    def with_project_config(self, *, path: str | Path | None = None, **overrides: Any) -> AgentBuilder:
        unknown = set(overrides) - _PROJECT_OPTIONS - _RUN_OPTIONS
        if unknown:
            raise TypeError(f"Unbekannte Projekt-Optionen: {sorted(unknown)}")
        # No arguments load the default project file, so its directory
        # remains the base for relative OKF/knowledge paths. Overrides
        # without a path instead create a genuinely configless SDK project.
        self._project_path = (
            Path(path) if path is not None
            else (default_config_file() if not overrides else None)
        )
        config = (load_config(Path(path)) if path is not None
                  else (load_config() if not overrides else AppConfig()))
        model_fields = set(ModelConfig.__dataclass_fields__)
        model_opts = {k: overrides[k] for k in model_fields if k in overrides}
        if "retry" in model_opts:
            model_opts["retry"] = _model_retry_config(model_opts["retry"])
        if model_opts:
            config = replace(config, model=replace(config.model, **model_opts))
        agent_opts = {key: overrides[key] for key in ("timezone", "system_prompt", "evidence_enabled", "sub_runs_enabled", "evidence_validation_enabled", "evidence_compaction", "mcp_tool_timeout", "planning_enabled", "max_planning_tool_calls")
                      if key in overrides}
        if "evidence_compaction" in agent_opts:
            agent_opts["evidence_compaction"] = parse_evidence_compaction(agent_opts["evidence_compaction"])
        if agent_opts:
            config = replace(config, agent=replace(config.agent, **agent_opts))
        phase_opts = {
            phase: replace(getattr(config.agent, phase), output_mode=overrides[f"{phase}_output_mode"])
            for phase in ("planning", "knowledge", "sub_run")
            if f"{phase}_output_mode" in overrides
        }
        for role in ("main", "sub_run"):
            role_opts = {key: overrides[f"{role}_{key}"]
                         for key in ("tool_deferring", "always_visible_tools")
                         if f"{role}_{key}" in overrides}
            if role_opts:
                phase_opts[role] = replace(phase_opts.get(role, getattr(config.agent, role)), **role_opts)
        if phase_opts:
            config = replace(config, agent=replace(config.agent, **phase_opts))
        for key in ("mcp_servers", "okf", "knowledge_vector", "knowledge", "logging",
                    "max_pdf_pages", "a2a_agents"):
            if key in overrides:
                value = overrides[key]
                if key == "mcp_servers":
                    if not isinstance(value, (tuple, list)) or not all(
                        isinstance(item, McpServerConfig) for item in value
                    ):
                        raise TypeError("mcp_servers requires McpServerConfig objects.")
                    value = tuple(value)
                if key == "knowledge" and value is not None and not isinstance(value, KnowledgeConfig):
                    raise TypeError("knowledge requires a KnowledgeConfig object.")
                if key == "a2a_agents":
                    if not isinstance(value, (tuple, list)) or not all(isinstance(a, A2AAgentConfig) for a in value):
                        raise TypeError("Project a2a_agents requires A2AAgentConfig objects.")
                    value = tuple(value)
                    if len({a.name for a in value}) != len(value):
                        raise ValueError("A2A agent names must be unique.")
                config = replace(config, **{key: value})
        if model_opts:
            if _model_config(asdict(config.model)) != config.model:
                raise ValueError("Invalid model configuration.")
        if "vision" in overrides:
            config = replace(config, vision=_vision_config(overrides["vision"], config.model))
        if agent_opts or phase_opts:
            _agent_config(asdict(config.agent))
        if "mcp_servers" in overrides:
            for server in config.mcp_servers:
                if server.built_in:
                    definition = {"name": server.name, "builtin": server.builtin_kind,
                                  "main_enabled": server.main_enabled, "config": server.config}
                    if server.builtin_kind is None or _mcp_server_config(definition) != server:
                        raise ValueError("Invalid built-in Knowledge MCP configuration.")
                    continue
                definition = (
                    {"name": server.name, "main_enabled": server.main_enabled}
                    if server.transport == "stdio"
                    else {
                        "name": server.name,
                        "transport": server.transport,
                        "main_enabled": server.main_enabled,
                        "url": server.url,
                        "headers": server.headers,
                        "config": server.config,
                        "compress_result": server.compress_result,
                        "compress_min_chars": server.compress_min_chars,
                    }
                )
                if _mcp_server_config(definition) != server:
                    raise ValueError("Invalid MCP project configuration.")
        from cli_agent.settings.config import knowledge_agent_options
        knowledge_agent_options(config)
        if config.knowledge is not None:
            unknown = set(config.knowledge.mcp_servers) - {s.name for s in config.mcp_servers} - {"os", "data"}
            if unknown:
                raise ValueError(f"Unknown Knowledge MCP servers: {sorted(unknown)}")
        self._project = config
        # Explicit file-backed prompts take precedence over an earlier inline
        # SDK prompt. A config without one leaves the inline prompt untouched.
        # Passing system_prompt=None explicitly clears the inline override.
        if "system_prompt" in overrides or config.agent.system_prompt is not None:
            self._system_prompt_override = None
        run_options = {k: v for k, v in overrides.items() if k in _RUN_OPTIONS}
        for key in ("max_tool_calls", "max_additional_knowledge_calls"):
            value = run_options.get(key)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{key} must be a nonnegative integer or None.")
        allowlist = run_options.get("tool_allowlist")
        if allowlist is not None:
            if not isinstance(allowlist, (tuple, list)) or any(
                not isinstance(name, str) or not name.strip() for name in allowlist
            ):
                raise ValueError("tool_allowlist must be a list or tuple of nonempty tool names.")
            run_options["tool_allowlist"] = tuple(allowlist)
        # Callback configuration is independent of project configuration.
        # Keep the existing approval callback across project updates, unless
        # a caller explicitly replaces or clears it in this call.
        if "approval_callback" not in run_options and "approval_callback" in self._run_options:
            run_options["approval_callback"] = self._run_options["approval_callback"]
        self._run_options = run_options
        return self

    def with_event_callback(self, callback: Any) -> AgentBuilder:
        """Receive safe, structured AgentEvent objects during execution."""
        if not callable(callback):
            raise TypeError("event callback must be callable")
        self._event_callback = callback
        return self

    def with_default_event_callback(self, *, verbose: bool = False) -> AgentBuilder:
        """Opt in to safe console progress output."""
        from functools import partial
        from .events import default_event_callback
        self._event_callback = partial(default_event_callback, verbose=verbose)
        return self

    def with_approval_callback(self, callback: Any) -> AgentBuilder:
        """Install a Python approval callback (True, False or 'session')."""
        if not callable(callback):
            raise TypeError("approval callback must be callable")
        self._run_options["approval_callback"] = callback
        return self

    def register_tool(self, function: Any, *, name: str | None = None,
                      description: str | None = None) -> AgentBuilder:
        from .python_tools import make_python_tool
        tool = make_python_tool(function, name=name, description=description)
        if any(existing.name == tool.name for existing in self._python_tools):
            raise ValueError("Duplicate Python tool")
        self._python_tools.append(tool)
        return self

    def with_system_prompt(self, text: str) -> AgentBuilder:
        """Override the base system prompt inline, without reading a file.

        Last explicit prompt setting wins: subsequent with_project_config()
        calls replace this override only if they specify a file-backed prompt.
        This does not change the tool, network or admin safety instructions.
        """
        from cli_agent.settings.project_config import MAX_SYSTEM_PROMPT_BYTES

        if not isinstance(text, str) or not text.strip():
            raise ValueError("system prompt must be a nonempty string")
        if "\x00" in text or len(text.encode("utf-8")) > MAX_SYSTEM_PROMPT_BYTES:
            raise ValueError("system prompt contains NUL or exceeds the size limit")
        self._system_prompt_override = text
        return self

    def with_tool_trace(
        self, *, include_arguments: bool = False,
        redact_keys: tuple[str, ...] = (),
    ) -> AgentBuilder:
        """Opt into bounded, redacted tool arguments on AgentResult.tool_calls.

        General AgentEvent notifications never contain tool arguments.
        redact_keys adds user-defined sensitive keys to the built-in list.
        """
        from .tool_trace import validate_redact_keys
        if not isinstance(include_arguments, bool):
            raise TypeError("include_arguments must be a bool")
        self._tool_trace_redact_keys = validate_redact_keys(redact_keys)
        self._tool_trace_include_arguments = include_arguments
        return self

    def with_knowledge_trace(self, *, include_content: bool = False) -> AgentBuilder:
        """Record host-verified Knowledge search and selection in SDK results.

        Disabled by default; raw document/chunk text is captured only when
        include_content=True. Neither setting changes Knowledge behavior.
        """
        if not isinstance(include_content, bool):
            raise TypeError("include_content must be a bool")
        self._knowledge_trace_include_content = include_content
        return self

    def _with_phase_agent(self, phase: str, agent: Any) -> AgentBuilder:
        from cli_agent.native.phase_agents import check_replacement
        check_replacement(phase, agent)
        self._phase_agents[phase] = agent
        return self

    def with_planning_agent(self, agent: NativeAgent[PlanningDependencies, PlanningOutput]) -> AgentBuilder:
        """Use a trusted native planning agent for SDK runs (not an admin policy sandbox)."""
        return self._with_phase_agent("planning", agent)

    def with_knowledge_agent(self, agent: NativeAgent[KnowledgeDependencies, KnowledgeOutput]) -> AgentBuilder:
        """Use a trusted native knowledge agent for SDK runs (not an admin policy sandbox)."""
        return self._with_phase_agent("knowledge", agent)

    def with_main_agent(self, agent: NativeAgent[MainDependencies, str]) -> AgentBuilder:
        """Use a trusted native main agent for SDK runs (not an admin policy sandbox)."""
        return self._with_phase_agent("main", agent)

    def with_image_extraction_agent(self, agent: NativeAgent[ImageExtractionDependencies, str]) -> AgentBuilder:
        """Use a trusted native image_extraction agent for SDK runs (not an admin policy sandbox)."""
        return self._with_phase_agent("image_extraction", agent)

    def with_evidence_validation_agent(self, agent: NativeAgent[EvidenceValidationDependencies, EvidenceValidationOutput]) -> AgentBuilder:
        """Use a trusted native evidence_validation agent for SDK runs (not an admin policy sandbox)."""
        return self._with_phase_agent("evidence_validation", agent)

    def with_sub_agent(self, agent: NativeAgent[SubAgentDependencies, SubAgentOutput]) -> AgentBuilder:
        """Use a trusted native sub agent for SDK runs (not an admin policy sandbox)."""
        return self._with_phase_agent("sub", agent)

    def build_deepeval_target(
        self, *, include_knowledge_content: bool = True,
    ) -> "DeepEvalTarget":
        """Optional DeepEval adapter; fresh SDK Agent for each golden.

        Intended for use within EvaluationDataset.evals_iterator(). It does not
        import DeepEval until the returned target's async ask() is called.
        The builder is snapshotted: subsequent mutations won't affect the
        target's SDK configuration.
        """
        if not isinstance(include_knowledge_content, bool):
            raise TypeError("include_knowledge_content must be a bool")
        from copy import copy
        from .deepeval_adapter import DeepEvalTarget

        snapshot = copy(self)
        snapshot._run_options = dict(self._run_options)
        snapshot._python_tools = list(self._python_tools)
        snapshot._phase_agents = dict(self._phase_agents)
        snapshot.with_knowledge_trace(include_content=include_knowledge_content)
        return DeepEvalTarget(snapshot.build)

    def build(self) -> "Agent":
        from .agent import Agent
        # An instance is a snapshot; subsequent builder updates do not affect it.
        return Agent(
            project_config=self._project,
            admin_config=self._admin,
            project_path=self._project_path,
            run_options=dict(self._run_options),
            event_callback=self._event_callback,
            python_tools=tuple(self._python_tools),
            knowledge_trace_include_content=self._knowledge_trace_include_content,
            system_prompt_override=self._system_prompt_override,
            tool_trace_include_arguments=self._tool_trace_include_arguments,
            tool_trace_redact_keys=self._tool_trace_redact_keys,
            phase_agents=dict(self._phase_agents),
        )
