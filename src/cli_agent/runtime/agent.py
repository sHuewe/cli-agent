from __future__ import annotations

from cli_agent.runtime.debug_trace import trace_event

from cli_agent.settings.a2a_config import A2AAgentConfig, A2ACredential, resolve_a2a_agents
from cli_agent.runtime.a2a_client import A2AClient


import datetime
import logging
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from cli_agent.settings.admin_config import McpPolicy
from cli_agent.runtime.agent_conversation import ConversationMixin
from cli_agent.runtime.skills import SkillManager, SKILL_TOOL_NAMES
from cli_agent.runtime.sandbox_tools import SandboxTools, is_sandbox_tool_name
from cli_agent.settings.sandbox_config import SandboxConfig
from cli_agent.settings.knowledge_defaults import DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS
from cli_agent.settings.mcp_defaults import DEFAULT_MCP_TOOL_TIMEOUT_SECONDS, validate_mcp_tool_timeout
from cli_agent.settings.planning_defaults import DEFAULT_MAX_PLANNING_TOOL_CALLS, validate_planning_options
from cli_agent.runtime.agent_mcp import McpLifecycleMixin
from cli_agent.runtime.agent_tools import AgentToolsMixin
from cli_agent.security.mcp_authorization import McpAuthorizationMixin
from cli_agent.state.agent_types import ApprovalCallback, ServerConfig, UserMessageCallback
from cli_agent.settings.config import LoggingConfig, TelemetryConfig, McpServerConfig, SkillsConfig, ModelConfig, KnowledgeConfig, validate_output_mode
from cli_agent.security.mcp_result_artifacts import McpResultArtifacts
from cli_agent.state.product_evidence import ProductEvidenceSession
from cli_agent.evidence.compaction import EvidenceCompactionConfig, parse_evidence_compaction
from cli_agent.models.model import ModelClient
from cli_agent.security.network_policy import NetworkConfig
from cli_agent.platform.workspace_access import normalize_workspace_access

logger = logging.getLogger("cli_agent.runtime.agent")

from cli_agent.runtime.agent_prompt import (
    render_main_prompt,
    BASE_SYSTEM_PROMPT as BASE_SYSTEM_PROMPT,
    MCP_TOOL_SYSTEM_RULE as MCP_TOOL_SYSTEM_RULE,
    EVIDENCE_WORKING_MEMORY_SYSTEM_RULE as EVIDENCE_WORKING_MEMORY_SYSTEM_RULE,
    MCP_INSTRUCTION_SYSTEM_RULE as MCP_INSTRUCTION_SYSTEM_RULE,
    REFERENCE_CONTEXT_SYSTEM_RULE as REFERENCE_CONTEXT_SYSTEM_RULE,
    WORKSPACE_TOOL_SYSTEM_RULE as WORKSPACE_TOOL_SYSTEM_RULE,
)

class CliAgent(McpLifecycleMixin, ConversationMixin, AgentToolsMixin, McpAuthorizationMixin):
    """Compose the product session, phase runner, live catalog and authorization."""

    def __init__(
        self,
        workspace_directory: Path,
        model_client: ModelClient,
        mcp_servers: tuple[McpServerConfig, ...],
        *,
        max_tool_calls: int = 200,
        mcp_tool_timeout: float = DEFAULT_MCP_TOOL_TIMEOUT_SECONDS,
        planning_enabled: bool = False,
        max_planning_tool_calls: int = DEFAULT_MAX_PLANNING_TOOL_CALLS,
        logging_config: LoggingConfig | None = None,
        config_file: Path | None = None,
        trace_step: str | None = None,
        network: NetworkConfig | None = None,
        mcp_policy: McpPolicy | None = None,
        approval_callback: ApprovalCallback | None = None,
        user_message_callback: UserMessageCallback | None = None,
        okf=None,
        knowledge_vector=None,
        knowledge_config: KnowledgeConfig | None = None,
        knowledge_config_file: Path | None = None,
        model_credential_rules=(),
        response_format: str = "text",
        output_schema: dict[str, Any] | None = None,
        workspace_access: str | None = None,
        agent_timezone: str | None = None,
        system_prompt: str | None = None,
        main_system_prompt: str | None = None,
        sub_run_system_prompt: str | None = None,
        main_exclude_mcp: tuple[str, ...] = (),
        sub_run_exclude_mcp: tuple[str, ...] = (),
        sub_run_tool_description: str | None = None,
        main_tool_deferring: bool = False,
        main_always_visible_tools: tuple[str, ...] = (),
        sub_run_tool_deferring: bool = False,
        sub_run_always_visible_tools: tuple[str, ...] = (),
        planning_output_mode: str = "tool",
        knowledge_output_mode: str = "tool",
        sub_run_output_mode: str = "tool",
        sdk_configless: bool = False,
        tool_allowlist: tuple[str, ...] | None = None,
        request_tool_limit: int | None = None,
        max_additional_knowledge_calls: int = DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS,
        evidence_enabled: bool = True,
        sub_runs_enabled: bool = True,
        evidence_validation_enabled: bool = False,
        evidence_compaction: EvidenceCompactionConfig = EvidenceCompactionConfig(),
        skills: SkillsConfig | None = None,
        initial_skills: tuple[str, ...] = (),
        automatic_skills: bool = True,
        sandbox_policy: SandboxConfig | None = None,
        skill_resources: dict[str, tuple[str, ...]] | None = None,
        a2a_agents: tuple[A2AAgentConfig, ...] = (),
        a2a_credentials: tuple[A2ACredential, ...] = (),
        vision_enabled: bool | None = None,
        vision_model_config: ModelConfig | None = None,
    ) -> None:
        self.mcp_tool_timeout = validate_mcp_tool_timeout(mcp_tool_timeout)
        self.planning_enabled, self.max_planning_tool_calls = validate_planning_options(
            planning_enabled, max_planning_tool_calls,
        )
        self.workspace_directory = workspace_directory.resolve()
        self._initialize_skills(
            skills, initial_skills, automatic_skills, sandbox_policy, skill_resources,
        )
        self._initialize_evidence(evidence_enabled, sub_runs_enabled, evidence_validation_enabled, evidence_compaction)
        self.model_client = model_client
        self._initialize_vision(vision_enabled, vision_model_config)
        self.mcp_servers = mcp_servers
        if okf is not None or knowledge_vector is not None:
            raise ValueError("Legacy Knowledge configuration is no longer supported; migrate to named [knowledge].mcp_servers.")
        if knowledge_config is not None and not isinstance(knowledge_config, KnowledgeConfig):
            raise ValueError("Invalid Knowledge configuration.")
        self._knowledge_config = knowledge_config
        self._initialize_request_limits(
            max_tool_calls, request_tool_limit, max_additional_knowledge_calls,
        )
        self.logging_config = logging_config or LoggingConfig()
        self._debug_trace = None  # Initialized by start() from effective settings.
        logger.info("evidence_validation_config enabled=%s",
                    evidence_enabled and evidence_validation_enabled)
        self.telemetry_config = TelemetryConfig()  # Set by configured entry points.
        self.config_file = config_file
        self.base_system_prompt = system_prompt if system_prompt is not None else BASE_SYSTEM_PROMPT
        self.main_system_prompt = main_system_prompt
        self.sub_run_system_prompt = sub_run_system_prompt
        self._main_exclude_mcp = frozenset(main_exclude_mcp)
        self._sub_run_exclude_mcp = frozenset(sub_run_exclude_mcp)
        self._sub_run_tool_description = sub_run_tool_description
        self.main_tool_deferring = main_tool_deferring
        self.main_always_visible_tools = tuple(main_always_visible_tools)
        self.sub_run_tool_deferring = sub_run_tool_deferring
        self.sub_run_always_visible_tools = tuple(sub_run_always_visible_tools)
        self.planning_output_mode = validate_output_mode(planning_output_mode, section="agent.planning")
        self.knowledge_output_mode = validate_output_mode(knowledge_output_mode, section="agent.knowledge")
        self.sub_run_output_mode = validate_output_mode(sub_run_output_mode, section="agent.sub_run")
        self._knowledge_config_file = knowledge_config_file if sdk_configless else config_file
        self.agent_timezone = agent_timezone
        self._timezone = ZoneInfo(agent_timezone) if agent_timezone is not None else None
        self.trace_step = trace_step
        self.network = network or NetworkConfig()
        self.mcp_policy = mcp_policy or McpPolicy()
        self._a2a_clients = {selection.tool_name: A2AClient(selection, identity, self.network)
                             for selection, identity in resolve_a2a_agents(a2a_agents, a2a_credentials, self.network)}
        self.approval_callback = approval_callback
        self.user_message_callback = user_message_callback
        self.workspace_access = normalize_workspace_access(workspace_access)
        self._result_artifacts = McpResultArtifacts(self.workspace_directory, mcp_servers)
        self._initialize_response_contract(response_format, output_schema)
        self._session_approved_tools: set[str] = set()
        self._disabled_tools: set[str] = set()
        self._flow_tool_allowlist: frozenset[str] | None = (
            frozenset(tool_allowlist) if tool_allowlist is not None else None
        )
        self._model_credential_rules = model_credential_rules
        self._knowledge_reentry_calls = 0
        self._knowledge_reentry_seen: set[str] = set()
        self.history: list[dict[str, Any]] = []
        self._initialize_mcp_state()

    def _initialize_skills(
        self, skills, initial_skills, automatic_skills, sandbox_policy, skill_resources,
    ) -> None:
        self._skills = SkillManager(
            skills.paths if skills and skills.enabled else (), self.workspace_directory,
            disabled=skills.disabled if skills else (),
            selected=None if automatic_skills else initial_skills,
            config=skills.config if skills else None,
            context_files=skills.context_files if skills else None,
            context_collections=skills.context_collections if skills else None,
            tools=skills.tools if skills else None,
            disabled_tools=skills.disabled_tools if skills else (),
            script_execution=skills.script_execution if skills else None,
        )
        self._skills.initialize(initial_skills, resources=skill_resources)
        self._sandbox_tools = SandboxTools(sandbox_policy or SandboxConfig(),
                                          allow_interpreter=automatic_skills)

    def _initialize_evidence(
        self, evidence_enabled: bool, sub_runs_enabled: bool, evidence_validation_enabled: bool,
        evidence_compaction: EvidenceCompactionConfig = EvidenceCompactionConfig(),
    ) -> None:
        for name, value in (("evidence_enabled", evidence_enabled), ("sub_runs_enabled", sub_runs_enabled),
                            ("evidence_validation_enabled", evidence_validation_enabled)):
            if type(value) is not bool:
                raise ValueError(f"{name} must be a boolean.")
        self._evidence_enabled = evidence_enabled
        self._evidence_validation_enabled = evidence_validation_enabled
        compaction = parse_evidence_compaction(evidence_compaction)
        self._evidence_state = ProductEvidenceSession(compaction=compaction) if evidence_enabled else None
        self._sub_runs = []
        # Delegation requires the existing source-backed evidence handoff.
        self._sub_run_enabled = evidence_enabled and sub_runs_enabled

    def _initialize_vision(
        self, vision_enabled: bool | None, vision_model_config: ModelConfig | None,
    ) -> None:
        self.vision_enabled = vision_enabled is True
        self._vision_explicit = vision_enabled is not None
        self._vision_model_config = vision_model_config if self.vision_enabled else None
        from cli_agent.runtime.image_extraction import ImageContext
        self._image_context = ImageContext()
        self._image_model_client = None
        self._image_reentry_calls = 0

    def _initialize_request_limits(
        self, max_tool_calls: int, request_tool_limit: int | None,
        max_additional_knowledge_calls: int,
    ) -> None:
        for name, value in (("request_tool_limit", request_tool_limit),
                            ("max_additional_knowledge_calls", max_additional_knowledge_calls)):
            if value is None and name == "request_tool_limit":
                continue
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer.")
        self.max_tool_calls = max_tool_calls if request_tool_limit is None else request_tool_limit
        # Explicit SDK budget spans coordinator and delegated model loops.
        # Knowledge selection retains its independently configured budget.
        self._request_tool_limit = request_tool_limit
        self._request_tool_calls = 0
        self.max_additional_knowledge_calls = max_additional_knowledge_calls

    def _initialize_response_contract(
        self, response_format: str, output_schema: dict[str, Any] | None,
    ) -> None:
        if response_format not in {"text", "json"}:
            raise ValueError("response_format muss 'text' oder 'json' sein.")
        if output_schema is not None:
            if response_format != "json":
                raise ValueError("output_schema requires response_format=json.")
            from cli_agent.models.json_contract import check_json_contract
            check_json_contract(output_schema)
        self.response_format = response_format
        self.output_schema = output_schema

    async def _request_additional_knowledge(self, question: str):
        from cli_agent.runtime.generic_knowledge import request_additional_knowledge
        return await request_additional_knowledge(self, question)

    def _trace_diagnostic(self, name: str, value: Any) -> None:
        trace_event(self, "diagnostic.snapshot", name=name, value=value)

    @staticmethod
    def _value_uses_workspace_placeholder(value: str | None) -> bool:
        if value is None:
            return False
        return (
            "{workspace_directory}" in value
            or "{project_directory}" in value
        )

    def _server_uses_workspace_placeholder(
        self,
        server_config: ServerConfig,
    ) -> bool:
        if server_config.transport == "stdio":
            values = [
                server_config.command,
                *server_config.args,
                *server_config.env.values(),
            ]
        elif server_config.transport == "streamable_http":
            values = [
                server_config.url,
                *server_config.headers.values(),
            ]
        else:
            return False
        return any(
            self._value_uses_workspace_placeholder(value)
            for value in values
        )

    def _main_tools_need_workspace_context(
        self,
        available_tool_names: list[str],
    ) -> bool:
        if any(name in available_tool_names for name in (
                t["function"]["name"] for t in self._server_tools.get("os", ()))):
            return True

        servers_with_active_tools = {
            server_name
            for server_name, tools in self._server_tools.items()
            if server_name in self._active_servers
            and any(
                self._tool_is_enabled(
                    str(tool.get("function", {}).get("name") or "")
                )
                for tool in tools
            )
        }
        return any(
            self._server_uses_workspace_placeholder(server_config)
            for server_name, server_config in self._server_configs.items()
            if server_name in servers_with_active_tools
        )

    def _format_current_time(self, now_utc: datetime.datetime) -> str:
        local = now_utc.astimezone(self._timezone)
        name = f" ({self.agent_timezone})" if self.agent_timezone else ""
        return f"Current local time: {local.isoformat()}{name}"

    def _build_system_prompt(self, *, has_reference_context: bool = False) -> str:
        available_tool_names = [
            tool["function"]["name"]
            for tool in self._model_tools()
            if tool["function"]["name"] not in SKILL_TOOL_NAMES
            and not is_sandbox_tool_name(tool["function"]["name"])
        ]
        active_instructions = [
            (name, instructions)
            for name, instructions in self._server_instructions.items()
            if name in self._active_servers
            and getattr(self._server_configs.get(name), "main_enabled", True)
            and self._mcp_server_in_role(name, role="main")
        ]
        from cli_agent.state.sub_runs import configured_worker_delegation
        return render_main_prompt(
            base_system_prompt=self.main_system_prompt or self.base_system_prompt,
            worker_delegation_configured=configured_worker_delegation(self),
            current_time=self._format_current_time(datetime.datetime.now(datetime.UTC)),
            available_tool_names=available_tool_names,
            active_instructions=active_instructions,
            needs_workspace_context=bool(available_tool_names)
            and self._main_tools_need_workspace_context(available_tool_names),
            has_reference_context=has_reference_context,
            vision_enabled=getattr(self, "vision_enabled", False),
            response_format=self.response_format,
            output_schema=self.output_schema,
        )

    def okf_status_snapshot(self) -> dict[str, bool]:
        # Compatibility for older UI/API clients; OKF is now an ordinary MCP.
        return {"configured": False, "enabled": False, "available": False}

    def set_okf_enabled(self, *, enabled: bool) -> bool:
        raise ValueError("OKF is now managed through named MCP servers.")
