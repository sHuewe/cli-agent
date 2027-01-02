from __future__ import annotations

from cli_agent.settings.a2a_config import A2AAgentConfig, parse_a2a_agents
from cli_agent.models.model import ModelRetryPolicy
from cli_agent.evidence.compaction import EvidenceCompactionConfig, parse_evidence_compaction

import os
import json
from datetime import date, datetime, time
import re
import tomllib
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cli_agent.settings.skill_bindings import (
    validate_skill_tools, validate_disabled_skill_tools, merge_skill_tools,
    validate_script_execution, merge_script_execution,
)
from cli_agent.settings.knowledge_defaults import DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS, DEFAULT_OKF_MAX_TOOL_CALLS
from cli_agent.settings.mcp_defaults import DEFAULT_MCP_TOOL_TIMEOUT_SECONDS, validate_mcp_tool_timeout
from cli_agent.settings.planning_defaults import DEFAULT_MAX_PLANNING_TOOL_CALLS, validate_planning_options


_FORBIDDEN_ROUTING_HEADERS = frozenset(
    {
        "host",
        ":authority",
        "forwarded",
        "connection",
        "proxy-connection",
        "proxy-authorization",
        "upgrade",
        "x-original-host",
    }
)


def _validated_user_headers(
    values: Any,
    *,
    section: str,
    allow_authorization: bool = True,
) -> dict[str, str]:
    if not isinstance(values, dict):
        raise ValueError(f"{section} muss eine Tabelle sein.")
    result: dict[str, str] = {}
    for raw_name, raw_value in values.items():
        name = str(raw_name).strip()
        if not name:
            raise ValueError(f"{section} contains an empty header name.")
        normalized = name.casefold()
        if normalized in _FORBIDDEN_ROUTING_HEADERS or normalized.startswith("x-forwarded-"):
            raise ValueError(
                f"{section} may not set the routing/proxy-sensitive header {name!r}. "
                "Host and routing are derived solely from the validated URL."
            )
        if normalized == "authorization" and not allow_authorization:
            raise ValueError(
                f"{section} may not set a static Authorization header. "
                "Use the designated credential mechanism "
                "instead of storing secrets in user configuration."
            )
        result[name] = str(raw_value)
    return result


def application_directory() -> Path:
    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "cli-agent"
    xdg_state_home = os.getenv("XDG_STATE_HOME")
    if xdg_state_home:
        return Path(xdg_state_home) / "cli-agent"
    return Path.home() / ".cli-agent"


def default_config_file() -> Path:
    return application_directory() / "config.toml"


def ensure_default_config_file() -> Path:
    config_file = default_config_file().expanduser()
    if config_file.exists():
        return config_file
    template = files("cli_agent.settings").joinpath("config.example.toml").read_text(encoding="utf-8")
    config_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        with config_file.open("x", encoding="utf-8") as handle:
            handle.write(template)
    except FileExistsError:
        pass
    return config_file


@dataclass(frozen=True)
class ModelConfig:
    provider: str = "ollama"
    model: str = "qwen3.5:9b"
    base_url: str = "http://localhost:11434/v1"
    api_key_env: str | None = None
    timeout: float = 120.0
    headers: dict[str, str] = field(default_factory=dict)
    context_length: int | None = None
    retry: ModelRetryPolicy | None = None


@dataclass(frozen=True)
class VisionSettings:
    enabled: bool = False
    overrides: dict[str, Any] = field(default_factory=dict)

    def resolve(self, main: ModelConfig) -> ModelConfig | None:
        if not self.enabled:
            return None
        from dataclasses import asdict
        import math
        import re
        config = _model_config({**asdict(main), **self.overrides})
        if not math.isfinite(config.timeout) or not 0 < config.timeout <= 540:
            raise ValueError("vision.timeout must be between 0 and 540 seconds.")
        if config.api_key_env and (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", config.api_key_env)
                                   or config.api_key_env.casefold() == "cli_agent_vision_config"):
            raise ValueError("vision.api_key_env must be an environment variable name.")
        if config.provider != main.provider and "base_url" not in self.overrides:
            raise ValueError("vision.base_url is required when changing provider.")
        return config


@dataclass(frozen=True)
class AgentRoleConfig:
    system_prompt: str | None = None
    exclude_mcp: tuple[str, ...] = ()
    tool_deferring: bool = field(default=False, kw_only=True)
    always_visible_tools: tuple[str, ...] = field(default=(), kw_only=True)


def validate_output_mode(value: Any, *, section: str) -> str:
    if not isinstance(value, str) or value not in {"tool", "prompted", "native"}:
        raise ValueError(f"{section}.output_mode must be tool, prompted or native.")
    return value


@dataclass(frozen=True)
class PhaseOutputConfig:
    output_mode: str = "tool"


@dataclass(frozen=True)
class SubRunRoleConfig(AgentRoleConfig):
    tool_description: str | None = None
    output_mode: str = "tool"


@dataclass(frozen=True)
class AgentConfig:
    timezone: str | None = None
    system_prompt: str | None = None
    evidence_enabled: bool = True
    sub_runs_enabled: bool = True
    evidence_validation_enabled: bool = False
    evidence_compaction: EvidenceCompactionConfig = field(default_factory=EvidenceCompactionConfig, kw_only=True)
    mcp_tool_timeout: float = DEFAULT_MCP_TOOL_TIMEOUT_SECONDS
    planning_enabled: bool = False
    max_planning_tool_calls: int = DEFAULT_MAX_PLANNING_TOOL_CALLS
    max_additional_knowledge_calls: int = DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS
    main: AgentRoleConfig = field(default_factory=AgentRoleConfig)
    sub_run: SubRunRoleConfig = field(default_factory=SubRunRoleConfig)
    planning: PhaseOutputConfig = field(default_factory=PhaseOutputConfig)
    knowledge: PhaseOutputConfig = field(default_factory=PhaseOutputConfig)



@dataclass(frozen=True)
class UiCommandButtonsConfig:
    tokens: bool = True
    add_web_context: bool = True
    clear_web_context: bool = True
    enable: bool = True
    disable: bool = True
    labels: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class UiButtonsConfig:
    new_session: bool = True
    list_sessions: bool = True
    reset_history: bool = True
    show_working_context: bool = True
    show_evidences: bool = True
    end_session: bool = True
    language_selector: bool = True
    commands: UiCommandButtonsConfig = field(default_factory=UiCommandButtonsConfig)
    labels: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class UiConfig:
    title: str = "cli-agent"
    show_metadata: bool = True
    icon: str | None = None
    default_language: str | None = None
    template: str | None = None
    theme: str = "bright"
    stylesheets: tuple[str, ...] = ()
    buttons: UiButtonsConfig = field(default_factory=UiButtonsConfig)
    allow_system_prompt_override: bool = False
    tools: dict[str, bool | str | dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class TelemetryConfig:
    enabled: bool = False
    service_name: str = "cli-agent"
    otlp_endpoint: str = "http://127.0.0.1:4317"
    sample_rate: float = 1.0


@dataclass(frozen=True)
class LoggingConfig:
    enabled: bool = True
    level: str = "INFO"
    file: Path = field(default_factory=lambda: application_directory().expanduser().resolve() / "logs" / "cli-agent.log")
    debug_trace: bool = False
    max_bytes: int = 5_000_000
    backup_count: int = 3


@dataclass(frozen=True)
class OkfConfig:
    repository: str
    max_tool_calls: int = DEFAULT_OKF_MAX_TOOL_CALLS
    max_read_bytes: int = 2_560_000
    compress_min_chars: int = 20_000
    required: bool = True
    best_effort: bool = False
    structured_selection: bool = False


@dataclass(frozen=True)
class VectorKnowledgeConfig:
    mode: str = "okf"  # "okf" (SQLite hybrid) or "chroma" (external read-only)
    source: str | None = None
    database: str = "knowledge.sqlite"
    collection: str = "knowledge"  # Chroma collection name
    provider: str = "ollama"
    model: str = "embeddinggemma"
    base_url: str = "http://localhost:11434"
    api_key_env: str | None = None
    search_limit: int = 5
    max_files: int = 10000
    required: bool = True


@dataclass(frozen=True)
class KnowledgeConfig:
    mcp_servers: tuple[str, ...]
    max_tool_calls: int = DEFAULT_OKF_MAX_TOOL_CALLS
    max_context_chars: int = 100_000

    def __post_init__(self):
        if (not isinstance(self.mcp_servers, tuple)
                or any(not isinstance(n, str) or not n.strip() or n != n.strip()
                       for n in self.mcp_servers)
                or len(set(self.mcp_servers)) != len(self.mcp_servers)):
            raise ValueError("knowledge.mcp_servers requires unique nonempty server names.")
        if type(self.max_tool_calls) is not int or not 1 <= self.max_tool_calls <= 200:
            raise ValueError("knowledge.max_tool_calls must be between 1 and 200.")
        if type(self.max_context_chars) is not int or not 1 <= self.max_context_chars <= 1_000_000:
            raise ValueError("knowledge.max_context_chars must be between 1 and 1000000.")


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    transport: str = "stdio"
    command: str | None = None
    args: tuple[str, ...] = ()
    literal_args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    compress_result: bool = False
    compress_min_chars: int = 8000
    built_in: bool = False
    required_workspace_access: str = "none"
    main_enabled: bool = True
    builtin_kind: str | None = None

    def allow_write_files(self) -> bool:
        return self.config.get("allow_write_files", False) is True


@dataclass(frozen=True)
class SkillsConfig:
    enabled: bool = False
    paths: tuple[Path, ...] = ()
    disabled: tuple[str, ...] = ()
    config: dict[str, dict[str, Any]] = field(default_factory=dict)
    context_files: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)
    context_collections: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    tools: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    disabled_tools: tuple[str, ...] = ()
    script_execution: dict[str, dict[str, str]] = field(default_factory=dict)


def validate_skill_names(values: Any, *, field: str) -> tuple[str, ...]:
    if (not isinstance(values, list) or any(
        not isinstance(name, str) or len(name) > 64
        or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None
        for name in values
    ) or len(set(values)) != len(values)):
        raise ValueError(f"{field} must be a list of unique valid skill names.")
    return tuple(values)


def validate_skill_config(values: Any, *, section: str = "skills.config") -> dict[str, dict[str, Any]]:
    """Bound JSON-compatible context data; no authority or executable settings."""
    if not isinstance(values, dict) or len(values) > 100:
        raise ValueError(f"{section} must be a table of at most 100 named skill tables.")
    validate_skill_names(list(values), field=section)

    def normalize(value: Any, depth: int = 0) -> Any:
        if depth > 16:
            raise ValueError(f"{section} exceeds the nesting limit.")
        if isinstance(value, dict):
            if not all(isinstance(k, str) for k in value):
                raise ValueError(f"{section} keys must be strings.")
            return {k: normalize(v, depth + 1) for k, v in value.items()}
        if isinstance(value, list):
            return [normalize(v, depth + 1) for v in value]
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        if type(value) in (str, bool, int, float):
            return value
        raise ValueError(f"{section} contains unsupported values.")

    result = {}
    total = 0
    for name, value in values.items():
        if not isinstance(value, dict):
            raise ValueError(f"{section} entries must be tables.")
        normalized = normalize(value)
        try:
            size = len(json.dumps(normalized, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"{section} contains invalid JSON values.") from exc
        total += size + len(name)
        if size > 8192 or total > 65536:
            raise ValueError(f"{section} exceeds the 8 KiB per skill or 64 KiB total limit.")
        result[name] = normalized
    return result


def validate_context_files(values: Any, *, section: str = "skills.context_files") -> dict[str, dict[str, dict[str, str]]]:
    """Normalize short and expanded references before merging or accessing files."""
    if not isinstance(values, dict) or len(values) > 100:
        raise ValueError(f"{section} must be a table of at most 100 named skill tables.")
    validate_skill_names(list(values), field=section)
    result = {}
    total = 0
    for name, entries in values.items():
        if not isinstance(entries, dict) or len(entries) > 16:
            raise ValueError(f"{section} must contain at most 16 named files per skill.")
        normalized: dict[str, dict[str, str]] = {}
        for label, reference in entries.items():
            if not isinstance(label, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", label):
                raise ValueError(f"{section} file labels must be 1..128 letters, digits, underscores or hyphens.")
            if isinstance(reference, str):
                entry = {"path": reference}
            elif isinstance(reference, dict) and "path" in reference and not set(reference) - {"path", "description", "mode"}:
                entry = dict(reference)
            else:
                raise ValueError(f"{section} entries must be filenames or tables with path and optional description and mode.")
            filename = entry["path"]
            if entry.get("mode", "inline") not in ("inline", "resource"):
                raise ValueError(f"{section} mode must be inline or resource.")
            if "description" in entry:
                description = entry["description"]
                if (not isinstance(description, str) or not description.strip()
                        or "\x00" in description or len(description.encode("utf-8")) > 2048):
                    raise ValueError(f"{section} descriptions must be nonempty text of at most 2 KiB.")
            if (not isinstance(filename, str) or not filename or len(filename) > 1024
                    or any(ord(ch) < 32 or ch in '\\:<>|?*"' for ch in filename)
                    or any(part in {"", ".", ".."} or part.endswith((".", " "))
                           or PureWindowsPath(part).is_reserved()
                           for part in filename.split("/"))):
                raise ValueError(f"{section} requires relative, slash-separated filenames without traversal or wildcards.")
            total += len(label.encode("utf-8")) + len(filename.encode("utf-8"))
            total += len(entry.get("description", "").encode("utf-8"))
            normalized[label] = entry
            if total > 65536:
                raise ValueError(f"{section} exceeds the 64 KiB reference limit.")
        result[name] = normalized
    return result


def validate_context_collections(values: Any, *, section: str = "skills.context_collections") -> dict:
    """Explicit nonrecursive directories of text resources, never implicit roots."""
    if not isinstance(values, dict) or len(values) > 100:
        raise ValueError(f"{section} must be a table of named skill tables.")
    validate_skill_names(list(values), field=section)
    result = {}
    total = 0
    for skill, entries in values.items():
        if not isinstance(entries, dict) or len(entries) > 8:
            raise ValueError(f"{section} permits at most 8 collections per skill.")
        result[skill] = {}
        for label, entry in entries.items():
            if (not isinstance(entry, dict) or set(entry) - {"directory", "extensions", "description"}
                    or not {"directory", "extensions"} <= set(entry)):
                raise ValueError(f"{section} requires directory and extensions.")
            # Share the exact same path, label and description validation as named files.
            validated = validate_context_files({skill: {label: {
                "path": entry["directory"], **({"description": entry["description"]}
                                                if "description" in entry else {})
            }}}, section=section)[skill][label]
            extensions = entry["extensions"]
            if (not isinstance(extensions, list) or not 1 <= len(extensions) <= 8
                    or any(not isinstance(ext, str) or not re.fullmatch(r"\.[a-zA-Z0-9]{1,16}", ext)
                           for ext in extensions)
                    or len({ext.casefold() for ext in extensions}) != len(extensions)):
                raise ValueError(f"{section} extensions must be unique file suffixes, e.g. .csv.")
            normalized = {"directory": validated["path"], "extensions": [ext.lower() for ext in extensions]}
            if "description" in validated:
                normalized["description"] = validated["description"]
            total += len(json.dumps({label: normalized}, ensure_ascii=False).encode("utf-8"))
            if total > 65536:
                raise ValueError(f"{section} exceeds the 64 KiB reference limit.")
            result[skill][label] = normalized
    return result


def _skills_config(values: Any) -> SkillsConfig:
    if not isinstance(values, dict) or set(values) - {"enabled", "paths", "disabled", "config", "context_files", "context_collections", "tools", "disabled_tools", "script_execution"}:
        raise ValueError("[skills] contains invalid options.")
    enabled = _bool_value(values, "enabled", False, section="skills")
    paths = values.get("paths", [str(application_directory() / "skills")])
    if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() for p in paths):
        raise ValueError("skills.paths must be a list of nonempty paths.")
    disabled = validate_skill_names(values.get("disabled", []), field="skills.disabled")
    return SkillsConfig(enabled, tuple(Path(p).expanduser() for p in paths), disabled,
                        validate_skill_config(values.get("config", {})),
                        validate_context_files(values.get("context_files", {})),
                        validate_context_collections(values.get("context_collections", {})),
                        validate_skill_tools(values.get("tools", {})),
                        validate_disabled_skill_tools(values.get("disabled_tools", [])),
                        validate_script_execution(values.get("script_execution", {})))


@dataclass(frozen=True)
class AppConfig:
    agent: AgentConfig = AgentConfig()
    ui: UiConfig = field(default_factory=UiConfig)
    model: ModelConfig = ModelConfig()
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    telemetry: TelemetryConfig = TelemetryConfig()
    mcp_servers: tuple[McpServerConfig, ...] = ()
    okf: OkfConfig | None = None
    knowledge_vector: VectorKnowledgeConfig | None = None
    knowledge: KnowledgeConfig | None = None
    max_pdf_pages: int = 100
    skills: SkillsConfig = field(default_factory=SkillsConfig)
    output_ai_label: str = "none"
    output_ai_label_position: str = "end"
    a2a_agents: tuple[A2AAgentConfig, ...] = ()
    vision: VisionSettings | None = None


def _bool_value(values: dict[str, Any], key: str, default: bool, *, section: str) -> bool:
    value = values.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{section}.{key} muss true oder false sein.")
    return value


def _agent_role_config(values: Any, *, sub_run: bool) -> AgentRoleConfig:
    section = "agent.sub_run" if sub_run else "agent.main"
    allowed = {"system_prompt", "exclude_mcp", "tool_deferring", "always_visible_tools"} | (
        {"tool_description", "output_mode"} if sub_run else set()
    )
    if not isinstance(values, dict) or set(values) - allowed:
        raise ValueError(f"[{section}] must be a table containing only: {sorted(allowed)}")
    prompt = values.get("system_prompt")
    if prompt is not None and (not isinstance(prompt, str) or not prompt.strip()):
        raise ValueError(f"{section}.system_prompt must be a nonempty filename.")
    excluded = values.get("exclude_mcp", [])
    # TOML arrays are lists; SDK dataclass round-trips preserve tuples.
    if (not isinstance(excluded, (list, tuple))
            or any(not isinstance(name, str) or not name or name != name.strip()
                   or "\x00" in name for name in excluded)
            or len(excluded) != len(set(excluded))):
        raise ValueError(f"{section}.exclude_mcp must be an array of unique nonempty MCP server names.")
    always_visible = values.get("always_visible_tools", [])
    if (not isinstance(always_visible, (list, tuple))
            or any(not isinstance(name, str) or not name or name != name.strip()
                   or "\x00" in name for name in always_visible)
            or len(always_visible) != len(set(always_visible))):
        raise ValueError(f"{section}.always_visible_tools must be an array of unique nonempty tool names.")
    deferring = {
        "tool_deferring": _bool_value(values, "tool_deferring", False, section=section),
        "always_visible_tools": tuple(always_visible),
    }
    if not sub_run:
        return AgentRoleConfig(prompt, tuple(excluded), **deferring)
    description = values.get("tool_description")
    if description is not None and (not isinstance(description, str) or not description.strip()
                                    or "\x00" in description or len(description) > 4000):
        raise ValueError(f"{section}.tool_description must be nonempty text (max 4000 characters).")
    return SubRunRoleConfig(prompt, tuple(excluded), description,
                            validate_output_mode(values.get("output_mode", "tool"), section=section),
                            **deferring)


def _phase_output_config(values: Any, *, section: str) -> PhaseOutputConfig:
    if not isinstance(values, dict) or set(values) - {"output_mode"}:
        raise ValueError(f"[{section}] must be a table containing only output_mode.")
    return PhaseOutputConfig(validate_output_mode(values.get("output_mode", "tool"), section=section))


def _agent_config(values: Any) -> AgentConfig:
    if not isinstance(values, dict):
        raise ValueError("[agent] must be a table.")
    if set(values) - {"timezone", "system_prompt", "evidence_enabled", "sub_runs_enabled", "evidence_validation_enabled", "evidence_compaction", "mcp_tool_timeout", "planning_enabled", "max_planning_tool_calls", "max_additional_knowledge_calls", "main", "sub_run", "planning", "knowledge"}:
        raise ValueError("[agent] contains unknown options.")
    timezone = values.get("timezone")
    if timezone is not None:
        if not isinstance(timezone, str) or not timezone or timezone != timezone.strip():
            raise ValueError("agent.timezone must be a valid IANA time zone.")
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(f"Invalid IANA time zone in agent.timezone: {timezone!r}") from exc
    system_prompt = values.get("system_prompt")
    if system_prompt is not None and (not isinstance(system_prompt, str) or not system_prompt.strip()):
        raise ValueError("agent.system_prompt must be a nonempty filename.")
    flags = {}
    for key in ("evidence_enabled", "sub_runs_enabled", "evidence_validation_enabled"):
        value = values.get(key, key != "evidence_validation_enabled")
        if type(value) is not bool:
            raise ValueError(f"agent.{key} must be a boolean.")
        flags[key] = value
    planning_enabled, max_planning_tool_calls = validate_planning_options(
        values.get("planning_enabled", False),
        values.get("max_planning_tool_calls", DEFAULT_MAX_PLANNING_TOOL_CALLS),
    )
    max_additional_knowledge_calls = values.get(
        "max_additional_knowledge_calls", DEFAULT_ADDITIONAL_KNOWLEDGE_CALLS,
    )
    if type(max_additional_knowledge_calls) is not int or max_additional_knowledge_calls < 0:
        raise ValueError("agent.max_additional_knowledge_calls must be a nonnegative integer.")
    return AgentConfig(
        timezone=timezone, system_prompt=system_prompt,
        evidence_compaction=parse_evidence_compaction(values.get("evidence_compaction", {})),
        main=_agent_role_config(values.get("main", {}), sub_run=False),
        sub_run=_agent_role_config(values.get("sub_run", {}), sub_run=True),
        planning=_phase_output_config(values.get("planning", {}), section="agent.planning"),
        knowledge=_phase_output_config(values.get("knowledge", {}), section="agent.knowledge"),
        max_additional_knowledge_calls=max_additional_knowledge_calls,
        planning_enabled=planning_enabled, max_planning_tool_calls=max_planning_tool_calls,
        mcp_tool_timeout=validate_mcp_tool_timeout(
            values.get("mcp_tool_timeout", DEFAULT_MCP_TOOL_TIMEOUT_SECONDS),
        ),
        **flags,
    )


def _logging_filename(name: str) -> str:
    """Portable basename, without device names, ADS or path syntax."""
    reserved = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,100}\.log", name)
        or name.split(".", 1)[0].casefold() in reserved
    ):
        raise ValueError("[logging].file requires a safe .log filename in the logs directory.")
    return name


def _logging_file(values: dict[str, Any], defaults: LoggingConfig) -> Path:
    from cli_agent.security.filesystem_security import path_entry_is_symlink_or_reparse

    raw = str(values.get("file", defaults.file.name)).strip()
    # Accept legacy bare filenames and the documented logs/<filename> spelling.
    if raw.startswith(("logs/", "logs\\")):
        raw = raw[5:]
    name = _logging_filename(raw)
    directory = application_directory().expanduser().resolve() / "logs"
    target = directory / name
    if path_entry_is_symlink_or_reparse(directory) or path_entry_is_symlink_or_reparse(target):
        raise ValueError("[logging].file must not refer to a symlink or reparse point.")
    if (directory.exists() and not directory.is_dir()) or (target.exists() and not target.is_file()):
        raise ValueError("[logging].file requires a regular log file in the logs directory.")
    return target


def _logging_config(values: dict[str, Any]) -> LoggingConfig:
    defaults = LoggingConfig()
    # Accept obsolete false values from previously generated configs, but never
    # silently broaden a selective content logging request to a full trace.
    for key in ("log_prompts", "log_tool_calls", "log_model_messages", "log_tool_results"):
        if _bool_value(values, key, False, section="[logging]"):
            raise ValueError(f"[logging].{key} was removed; use logging.debug_trace with an administrative grant.")
    return LoggingConfig(
        enabled=_bool_value(values, "enabled", defaults.enabled, section="[logging]"),
        level=str(values.get("level", defaults.level)).upper(),
        file=_logging_file(values, defaults),
        debug_trace=_bool_value(values, "debug_trace", defaults.debug_trace, section="[logging]"),
        max_bytes=int(values.get("max_bytes", defaults.max_bytes)),
        backup_count=int(values.get("backup_count", defaults.backup_count)),
    )


def _telemetry_config(values: Any) -> TelemetryConfig:
    """Only an explicitly enabled, local OTLP receiver may receive traces."""
    if not isinstance(values, dict):
        raise ValueError("[telemetry] must be a table.")
    if set(values) - {"enabled", "service_name", "otlp_endpoint", "sample_rate"}:
        raise ValueError("[telemetry] contains unknown options.")
    enabled = _bool_value(values, "enabled", False, section="telemetry")
    service = values.get("service_name", "cli-agent")
    if not isinstance(service, str) or not 1 <= len(service) <= 64 or not all(
        c.isascii() and (c.isalnum() or c in "._-") for c in service
    ):
        raise ValueError("telemetry.service_name must be 1-64 ASCII letters, digits, '.', '_' or '-'.")
    endpoint = values.get("otlp_endpoint", "http://127.0.0.1:4317")
    if not isinstance(endpoint, str):
        raise ValueError("telemetry.otlp_endpoint must be a URL.")
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("telemetry.otlp_endpoint has an invalid port or hostname.") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
        or port is None or port < 1 or port > 65535
        or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
        or "\\" in endpoint or any(c.isspace() for c in endpoint)
    ):
        raise ValueError("telemetry.otlp_endpoint must be a loopback URL with an explicit port and no path.")
    sample = values.get("sample_rate", 1.0)
    if isinstance(sample, bool) or not isinstance(sample, (int, float)) or not 0 <= sample <= 1:
        raise ValueError("telemetry.sample_rate must be between 0 and 1.")
    return TelemetryConfig(
        enabled=enabled, service_name=service,
        otlp_endpoint=endpoint.rstrip("/"), sample_rate=float(sample),
    )


def _model_retry_config(values: Any) -> ModelRetryPolicy | None:
    if values is None or isinstance(values, ModelRetryPolicy):
        return values
    if not isinstance(values, dict) or set(values) - {
        "max_attempts", "initial_delay_seconds", "backoff_multiplier", "max_delay_seconds",
    }:
        raise ValueError("[model.retry] must be a table containing only retry policy options.")
    try:
        return ModelRetryPolicy(**values)
    except ValueError as exc:
        raise ValueError(f"Invalid [model.retry]: {exc}") from exc


def _model_config(values: dict[str, Any]) -> ModelConfig:
    defaults = ModelConfig()
    provider = str(values.get("provider", defaults.provider)).strip().lower()
    if provider not in {"ollama", "openai"}:
        raise ValueError(f"Unsupported model provider: {provider!r}.")
    model = str(values.get("model", defaults.model)).strip()
    base_url = str(values.get("base_url", defaults.base_url)).strip()
    if not model:
        raise ValueError("[model].model darf nicht leer sein.")
    if not base_url:
        raise ValueError("[model].base_url darf nicht leer sein.")
    api_key_env_value = values.get("api_key_env")
    api_key_env = str(api_key_env_value).strip() if api_key_env_value is not None else None
    raw_headers = values.get("headers", {})
    headers = _validated_user_headers(
        raw_headers,
        section="[model].headers",
        allow_authorization=False,
    )
    raw_context_length = values.get("context_length")
    if raw_context_length is None:
        context_length = None
    elif not isinstance(raw_context_length, int) or isinstance(raw_context_length, bool) or raw_context_length <= 0:
        raise ValueError("[model].context_length muss eine positive Ganzzahl sein.")
    else:
        context_length = raw_context_length
    return ModelConfig(
        provider=provider,
        model=model,
        base_url=base_url.rstrip("/"),
        api_key_env=api_key_env,
        timeout=float(values.get("timeout", defaults.timeout)),
        headers=headers,
        context_length=context_length,
        retry=_model_retry_config(values.get("retry")),
    )


def _vision_config(values: Any, model: ModelConfig) -> VisionSettings:
    allowed = (set(ModelConfig.__dataclass_fields__) - {"retry"}) | {"enabled"}
    if not isinstance(values, dict) or set(values) - allowed:
        raise ValueError(
            "[vision] must be a table containing only enabled and model options "
            "(retry is inherited from [model.retry])."
        )
    settings = VisionSettings(_bool_value(values, "enabled", False, section="vision"),
                              {key: value for key, value in values.items() if key != "enabled"})
    settings.resolve(model)
    return settings


def vision_agent_options(config: AppConfig) -> dict[str, Any]:
    # Absence preserves legacy VISION_* tool configuration; explicit false wins.
    vision = getattr(config, "vision", None)
    if vision is None:
        return {}
    return {"vision_enabled": vision.enabled, "vision_model_config": vision.resolve(config.model)}


def knowledge_agent_options(config: AppConfig) -> dict[str, Any]:
    """Reject removed runtime modes; indexing configuration remains independent."""
    if config.okf is not None or config.knowledge_vector is not None:
        raise ValueError("Legacy [okf]/[knowledge.vector] runtime configuration was removed; migrate to named [knowledge].mcp_servers.")
    # Keep null legacy constructor arguments for compatible factories.
    options = {"okf": None, "knowledge_vector": None}
    if getattr(config, "knowledge", None) is not None:
        options["knowledge_config"] = config.knowledge
    return options


def _okf_config(values: dict[str, Any]) -> OkfConfig:
    repository = str(values.get("repository", "")).strip()
    if not repository:
        raise ValueError("[okf].repository darf nicht leer sein.")
    return OkfConfig(
        repository=repository,
        max_tool_calls=int(values.get("max_tool_calls", DEFAULT_OKF_MAX_TOOL_CALLS)),
        max_read_bytes=int(values.get("max_read_bytes", 2_560_000)),
        compress_min_chars=int(values.get("compress_min_chars", 20_000)),
        required=_bool_value(values, "required", True, section="[okf]"),
        best_effort=_bool_value(values, "best_effort", False, section="[okf]"),
        structured_selection=_bool_value(values, "structured_selection", False, section="[okf]"),
    )


def _vector_config(values: dict[str, Any], *, has_okf: bool) -> VectorKnowledgeConfig:
    allowed = {
        "backend", "mode", "source", "database", "collection",
        "provider", "model", "base_url", "api_key_env",
        "search_limit", "max_files", "required",
    }
    if set(values) - allowed:
        raise ValueError("[knowledge.vector] contains unknown options.")
    backend = values.get("backend", "sqlite")
    if backend not in {"sqlite", "chroma"}:
        raise ValueError("knowledge.vector.backend muss 'sqlite' oder 'chroma' sein.")
    mode = values.get("mode", "okf")
    provider = values.get("provider", "ollama")
    if provider not in {"ollama", "openai"}:
        raise ValueError("knowledge.vector.provider muss 'ollama' oder 'openai' sein.")
    if backend == "sqlite":
        if mode != "okf":
            raise ValueError("SQLite vector RAG supports only mode='okf'.")
        if not has_okf:
            raise ValueError("Vector RAG requires an [okf] configuration.")
        if "collection" in values:
            raise ValueError("knowledge.vector.collection is allowed only for Chroma.")
    else:
        if "mode" in values:
            raise ValueError("Chroma verwendet backend='chroma' ohne mode.")
        if "max_files" in values:
            raise ValueError("knowledge.vector.max_files is not applicable to Chroma.")
        mode = "chroma"
    if values.get("source") is not None:
        raise ValueError("knowledge.vector.source ist nicht erlaubt.")
    for key in ("database", "model", "base_url"):
        if not isinstance(values.get(key, "x"), str) or not values.get(key, "x").strip():
            raise ValueError(f"knowledge.vector.{key} darf nicht leer sein.")
    collection = values.get("collection", "knowledge")
    if not isinstance(collection, str) or not collection.strip():
        raise ValueError("knowledge.vector.collection darf nicht leer sein.")
    for key, upper in (("search_limit", 20), ("max_files", 100000)):
        value = values.get(key, 5 if key == "search_limit" else 10000)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
            raise ValueError(f"knowledge.vector.{key} muss zwischen 1 und {upper} liegen.")
    env = values.get("api_key_env")
    if env is not None and (not isinstance(env, str) or not env.strip()):
        raise ValueError("api_key_env muss ein nicht-leerer Variablenname sein.")
    return VectorKnowledgeConfig(
        mode=mode, source=None,
        database=values.get("database", "knowledge.sqlite"),
        collection=collection, provider=provider,
        model=values.get("model", "embeddinggemma"),
        base_url=values.get("base_url", "http://localhost:11434"),
        api_key_env=env, search_limit=values.get("search_limit", 5),
        max_files=values.get("max_files", 10000),
        required=_bool_value(values, "required", True, section="[knowledge.vector]"),
    )

def _mcp_server_config(values: dict[str, Any]) -> McpServerConfig:
    name = str(values.get("name", "")).strip()
    transport = str(values.get("transport", "stdio")).strip().lower()
    if not name:
        raise ValueError("Every [[mcp_servers]] entry requires a name.")
    if name.casefold() == "knowledge_reentry":
        raise ValueError("MCP server name 'knowledge_reentry' is reserved for an internal agent tool.")
    if "builtin" in values:
        from cli_agent.settings.knowledge_sources import builtin_knowledge_config
        return builtin_knowledge_config(values)
    main_enabled = _bool_value(values, "main_enabled", True, section=f"MCP server {name!r}")
    if transport not in {"stdio", "streamable_http"}:
        raise ValueError(f"Unsupported MCP transport for {name!r}: {transport!r}.")

    if transport == "stdio":
        extra_keys = set(values) - {"name", "main_enabled"}
        if extra_keys:
            raise ValueError(
                f"The stdio MCP server {name!r} may be referenced in user configuration only "
                "by name. Launch configuration is defined exclusively "
                "in [[mcp.trusted_servers]] of admin policy."
            )
        return McpServerConfig(name=name, main_enabled=main_enabled)

    raw_args = values.get("args", [])
    if not isinstance(raw_args, list) or not all(isinstance(value, str) for value in raw_args):
        raise ValueError(f"args von MCP-Server {name!r} muss eine String-Liste sein.")
    raw_config = values.get("config", {})
    if not isinstance(raw_config, dict):
        raise ValueError(f"config von MCP-Server {name!r} muss eine Tabelle sein.")
    raw_env = values.get("env", {})
    if not isinstance(raw_env, dict):
        raise ValueError(f"env von MCP-Server {name!r} muss eine Tabelle sein.")
    raw_headers = values.get("headers", {})
    headers = _validated_user_headers(
        raw_headers,
        section=f"headers von MCP-Server {name!r}",
        allow_authorization=False,
    )
    command_value = values.get("command")
    command = str(command_value).strip() if command_value is not None else None
    url_value = values.get("url")
    url = str(url_value).strip() if url_value is not None else None
    if not url:
        raise ValueError(f"The HTTP MCP server {name!r} requires a url.")
    if command or raw_args or raw_env:
        raise ValueError(f"The HTTP MCP server {name!r} must not contain command, args or env.")
    compress_result = values.get("compress_result", False)
    if not isinstance(compress_result, bool):
        raise ValueError(f"compress_result von MCP-Server {name!r} muss true oder false sein.")
    compress_min_chars = values.get("compress_min_chars", 8_000)
    if not isinstance(compress_min_chars, int) or isinstance(compress_min_chars, bool) or compress_min_chars < 0:
        raise ValueError(f"compress_min_chars von MCP-Server {name!r} muss eine nichtnegative Ganzzahl sein.")
    return McpServerConfig(
        name=name,
        transport=transport,
        url=url,
        headers=headers,
        config=raw_config,
        compress_result=compress_result,
        compress_min_chars=compress_min_chars,
        main_enabled=main_enabled,
    )


def _ui_button_setting(
    options: dict[str, Any], name: str, *, section: str,
) -> tuple[bool, str | None]:
    """Accept the legacy boolean or an explicit {visible, label} table."""
    value = options.get(name, True)
    if isinstance(value, bool):
        return value, None
    if not isinstance(value, dict):
        raise ValueError(f"{section}.{name} must be a boolean or a button settings table.")
    if set(value) - {"visible", "label"}:
        raise ValueError(f"{section}.{name} contains unknown options.")
    visible = _bool_value(value, "visible", True, section=f"{section}.{name}")
    label = value.get("label")
    if label is not None and (
        not isinstance(label, str)
        or not label
        or label != label.strip()
        or len(label) > 120
        or any(ord(char) < 32 or ord(char) == 127 for char in label)
    ):
        raise ValueError(f"{section}.{name}.label must be nonempty text of at most 120 characters without control characters.")
    return visible, label


def _ui_button_group(
    options: dict[str, Any], names: tuple[str, ...], *, section: str,
) -> tuple[dict[str, bool], dict[str, str]]:
    parsed = {
        name: _ui_button_setting(options, name, section=section)
        for name in names
    }
    return (
        {name: visible for name, (visible, _label) in parsed.items()},
        {name: label for name, (_visible, label) in parsed.items() if label is not None},
    )


def _ui_tool_display_settings(values: Any) -> dict[str, bool | str | dict[str, str]]:
    """Exact-name presentation overrides, independent of tool authorization."""
    from cli_agent.interfaces.web_ui_locales import available_locales

    if not isinstance(values, dict) or len(values) > 512:
        raise ValueError("[ui.tools] must be a table of at most 512 tool display settings.")

    def valid_text(value: Any, limit: int) -> bool:
        return (isinstance(value, str) and 0 < len(value) <= limit
                and value == value.strip()
                and all(ord(char) >= 32 and ord(char) != 127 for char in value))

    result = {}
    locales = set(available_locales()) if values else set()
    for name, value in values.items():
        if not valid_text(name, 256):
            raise ValueError("ui.tools keys must be nonempty technical names of at most 256 characters without controls.")
        if isinstance(value, bool) or valid_text(value, 120):
            result[name] = value
        elif (isinstance(value, dict) and value and set(value) <= locales
              and all(valid_text(label, 120) for label in value.values())):
            result[name] = dict(value)
        else:
            raise ValueError(
                f"ui.tools.{name} must be a boolean, a nonempty label (max 120 characters, no controls), "
                "or a table of such labels keyed by available UI locales."
            )
    return result


def _ui_config(values: Any) -> UiConfig:
    """Parse presentation-only browser settings, with strict field validation."""
    if not isinstance(values, dict):
        raise ValueError("[ui] must be a table.")
    if set(values) - {"title", "show_metadata", "icon", "default_language", "template", "theme", "stylesheets", "buttons", "allow_system_prompt_override", "tools"}:
        raise ValueError("[ui] contains unknown options.")

    title = values.get("title", "cli-agent")
    if (
        not isinstance(title, str)
        or not title
        or title != title.strip()
        or len(title) > 120
        or any(ord(char) < 32 or ord(char) == 127 for char in title)
    ):
        raise ValueError("ui.title must be a nonempty title of at most 120 characters without control characters.")

    # None uses the built-in CSS icon, "" hides it, other strings are glyphs
    # or a private project image under .cli-agent/ui/.
    icon = values.get("icon")
    if icon is not None:
        if not isinstance(icon, str) or icon != icon.strip() or any(
            ord(char) < 32 or ord(char) == 127 for char in icon
        ):
            raise ValueError("ui.icon must be a symbol or an image under ui/.")
        if icon.startswith("ui/"):
            from cli_agent.settings.project_config import validate_project_ui_image_name
            validate_project_ui_image_name(icon)
        elif len(icon) > 16 or "/" in icon or "\\" in icon:
            raise ValueError("ui.icon must be a short symbol (at most 16 characters), or a supported image under ui/.")

    default_language = values.get("default_language")
    if default_language is not None:
        from cli_agent.interfaces.web_ui_locales import available_locales
        if (
            not isinstance(default_language, str)
            or default_language != default_language.strip()
            or default_language not in available_locales()
        ):
            raise ValueError("ui.default_language must name an available UI translation.")

    template = values.get("template")
    if template is not None:
        from cli_agent.settings.project_config import validate_project_ui_template_name
        validate_project_ui_template_name(template)

    theme = values.get("theme", "bright")
    if not isinstance(theme, str) or theme not in {"bright", "dark"}:
        raise ValueError("ui.theme must be 'bright' or 'dark'.")

    stylesheets = values.get("stylesheets", [])
    if not isinstance(stylesheets, list) or len(stylesheets) > 8:
        raise ValueError("ui.stylesheets must be a list of at most 8 CSS files.")
    from cli_agent.settings.project_config import validate_project_ui_stylesheet_name
    for stylesheet in stylesheets:
        validate_project_ui_stylesheet_name(stylesheet)
    if len(stylesheets) != len(set(stylesheets)):
        raise ValueError("ui.stylesheets must not contain duplicates.")

    buttons = values.get("buttons", {})
    if not isinstance(buttons, dict):
        raise ValueError("[ui.buttons] must be a table.")
    button_fields = (
        "new_session", "list_sessions", "reset_history",
        "show_working_context", "show_evidences", "end_session", "language_selector",
    )
    if set(buttons) - {*button_fields, "commands"}:
        raise ValueError("[ui.buttons] contains unknown options.")

    commands = buttons.get("commands", {})
    if not isinstance(commands, dict):
        raise ValueError("[ui.buttons.commands] must be a table.")
    command_fields = (
        "tokens", "add_web_context", "clear_web_context", "enable", "disable",
    )
    if set(commands) - set(command_fields):
        raise ValueError("[ui.buttons.commands] contains unknown options.")

    command_visible, command_labels = _ui_button_group(
        commands, command_fields, section="ui.buttons.commands",
    )
    button_visible, button_labels = _ui_button_group(
        buttons, button_fields, section="ui.buttons",
    )
    command_config = UiCommandButtonsConfig(
        **command_visible, labels=command_labels,
    )
    button_config = UiButtonsConfig(
        **button_visible, commands=command_config, labels=button_labels,
    )
    return UiConfig(
        title=title, show_metadata=_bool_value(values, "show_metadata", True, section="ui"),
        icon=icon, default_language=default_language, template=template,
        theme=theme, stylesheets=tuple(stylesheets), buttons=button_config,
        allow_system_prompt_override=_bool_value(values, "allow_system_prompt_override", False, section="ui"),
        tools=_ui_tool_display_settings(values.get("tools", {})),
    )


def _parse_config_values(values: dict[str, Any]) -> AppConfig:
    if _bool_value(values, "dump_llm_context", False, section="Root-Konfiguration"):
        raise ValueError("dump_llm_context was removed; explicitly request logging.debug_trace instead.")
    """Validate the effective configuration after field-level overrides."""
    if "network" in values:
        raise ValueError(
            "[network] is no longer user configuration. Network allowlists "
            "are loaded only from machine-wide admin_config.toml."
        )
    model_values = values.get("model", {})
    if not isinstance(model_values, dict):
        raise ValueError("[model] in der Konfiguration muss eine Tabelle sein.")
    logging_values = values.get("logging", {})
    if not isinstance(logging_values, dict):
        raise ValueError("[logging] in der Konfiguration muss eine Tabelle sein.")
    raw_servers = values.get("mcp_servers")
    if raw_servers is None:
        mcp_servers = ()
    else:
        if not isinstance(raw_servers, list):
            raise ValueError("[[mcp_servers]] muss eine Liste von Tabellen sein.")
        mcp_servers = tuple(_mcp_server_config(value) for value in raw_servers)
        names = [server.name for server in mcp_servers]
        if len(names) != len(set(names)):
            raise ValueError("MCP server names must be unique.")
    pdf_values = values.get("pdf", {})
    if not isinstance(pdf_values, dict):
        raise ValueError("[pdf] muss eine Tabelle sein.")
    if set(pdf_values) - {"max_pdf_pages"}:
        raise ValueError("[pdf] contains unknown options.")
    max_pdf_pages = pdf_values.get("max_pdf_pages", 100)
    if isinstance(max_pdf_pages, bool) or not isinstance(max_pdf_pages, int) or not 1 <= max_pdf_pages <= 2_000:
        raise ValueError("pdf.max_pdf_pages muss zwischen 1 und 2000 liegen.")
    okf = _okf_config(values.get("okf", {})) if "okf" in values else None
    if okf is not None and any(
        server.name.casefold() == "okf" for server in mcp_servers
    ):
        raise ValueError(
            "Der MCP-Servername 'okf' ist reserviert, wenn [okf] konfiguriert ist."
        )
    knowledge_values = values.get("knowledge", {})
    if not isinstance(knowledge_values, dict) or set(knowledge_values) - {
        "vector", "mcp_servers", "max_tool_calls", "max_context_chars",
    }:
        raise ValueError("[knowledge] contains unknown options.")
    vector_values = knowledge_values.get("vector")
    if vector_values is not None and not isinstance(vector_values, dict):
        raise ValueError("[knowledge.vector] muss eine Tabelle sein.")
    knowledge_vector = _vector_config(vector_values, has_okf=okf is not None) if vector_values is not None else None
    knowledge = None
    if "mcp_servers" in knowledge_values:
        if okf is not None or knowledge_vector is not None:
            raise ValueError("Use either named Knowledge MCP servers or legacy [okf]/[knowledge.vector], not both.")
        names = knowledge_values["mcp_servers"]
        if not isinstance(names, list):
            raise ValueError("knowledge.mcp_servers must be an array of server names.")
        knowledge = KnowledgeConfig(
            tuple(names),
            knowledge_values.get("max_tool_calls", DEFAULT_OKF_MAX_TOOL_CALLS),
            knowledge_values.get("max_context_chars", 100_000),
        )
        unknown = set(knowledge.mcp_servers) - {s.name for s in mcp_servers} - {"os", "data"}
        if unknown:
            raise ValueError(f"Unknown Knowledge MCP servers: {sorted(unknown)}")
    elif set(knowledge_values) - {"vector"}:
        raise ValueError("Knowledge limits require knowledge.mcp_servers.")
    from cli_agent.settings.output_labels import parse_output_policy, parse_output_position
    return AppConfig(
        output_ai_label=parse_output_policy(values.get("output", {}), "ai_label"),
        output_ai_label_position=parse_output_position(values.get("output", {})),
        knowledge_vector=knowledge_vector,
        knowledge=knowledge,
        agent=_agent_config(values.get("agent", {})),
        ui=_ui_config(values.get("ui", {})),
        model=_model_config(model_values),
        vision=_vision_config(values["vision"], _model_config(model_values)) if "vision" in values else None,
        logging=_logging_config(logging_values),
        telemetry=_telemetry_config(values.get("telemetry", {})),
        mcp_servers=mcp_servers,
        a2a_agents=parse_a2a_agents(values.get("a2a_agents", [])),
        okf=okf,
        max_pdf_pages=max_pdf_pages,
        skills=_skills_config(values.get("skills", {})) if "skills" in values else SkillsConfig(),
    )

def load_config(path: Path | None = None, *, workspace: Path | None = None) -> AppConfig:
    """Read global config and optionally overlay workspace/.cli-agent/project.toml."""
    if path is None:
        config_file = ensure_default_config_file()
    else:
        config_file = path.expanduser()
        if not config_file.exists():
            raise FileNotFoundError(
                f"Explizit angegebene Konfigurationsdatei existiert nicht: {config_file}"
            )
    values: dict[str, Any] = {}
    if config_file.exists():
        with config_file.open("rb") as handle:
            values = tomllib.load(handle)
    if isinstance(values.get("ui"), dict) and "allow_system_prompt_override" in values["ui"]:
        raise ValueError("ui.allow_system_prompt_override is only allowed in workspace project.toml.")
    if workspace is not None:
        from cli_agent.settings.project_config import (
            merge_project_overrides, read_project_overrides,
        )
        overrides = read_project_overrides(workspace)
        project_logging = overrides.get("logging", {})
        if not isinstance(project_logging, dict):
            raise ValueError("Project [logging] must be a table.")
        if {"file", "max_bytes", "backup_count"} & project_logging.keys():
            raise ValueError("Project [logging] may not override file, max_bytes or backup_count.")
        if "skills" in overrides:
            project_skills = overrides["skills"]
            if not isinstance(project_skills, dict) or set(project_skills) - {"enabled", "disabled", "config", "context_files", "context_collections", "tools", "disabled_tools", "script_execution"}:
                raise ValueError("Project [skills] may only restrict globally configured skills or supply context data and tool bindings.")
            if "enabled" in project_skills and project_skills["enabled"] is not False:
                raise ValueError("Project skills.enabled may only be false.")
            disabled = validate_skill_names(
                project_skills.get("disabled", []), field="project skills.disabled",
            )
            # Validate the base section before applying restrictions. A project
            # cannot replace paths, enable skills or remove global exclusions.
            base_skills = _skills_config(values.get("skills", {}))
            project_context = validate_skill_config(project_skills.get("config", {}), section="project skills.config")
            project_files = validate_context_files(project_skills.get("context_files", {}),
                                                   section="project skills.context_files")
            project_collections = validate_context_collections(project_skills.get("context_collections", {}),
                                                               section="project skills.context_collections")
            project_tools = validate_skill_tools(project_skills.get("tools", {}))
            project_disabled_tools = validate_disabled_skill_tools(project_skills.get("disabled_tools", []))
            project_execution = validate_script_execution(project_skills.get("script_execution", {}))
            values["skills"] = {
                "enabled": base_skills.enabled and project_skills.get("enabled", True),
                "paths": [str(p) for p in base_skills.paths],
                "disabled": list(dict.fromkeys((*base_skills.disabled, *disabled))),
                "config": merge_project_overrides(base_skills.config, project_context),
                "tools": merge_skill_tools(base_skills.tools, project_tools),
                "script_execution": merge_script_execution(base_skills.script_execution, project_execution),
                "disabled_tools": list(dict.fromkeys((*base_skills.disabled_tools, *project_disabled_tools))),
                # A reference (path + description) is atomic: a changed
                # path must not inherit stale metadata from the user entry.
                "context_files": {
                    name: {**base_skills.context_files.get(name, {}), **project_files.get(name, {})}
                    for name in dict.fromkeys((*base_skills.context_files, *project_files))
                },
                "context_collections": {
                    name: {**base_skills.context_collections.get(name, {}), **project_collections.get(name, {})}
                    for name in dict.fromkeys((*base_skills.context_collections, *project_collections))
                },
            }
            overrides = {key: value for key, value in overrides.items() if key != "skills"}
        values = merge_project_overrides(values, overrides)
    return _parse_config_values(values)
