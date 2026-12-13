"""Declarative, host-loaded adapters for authorized installed skill scripts.

No skill-specific code is imported into the host. A binding describes only
a fixed script and argv construction; the sandbox remains the authority.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import hashlib
import math
import re
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from cli_agent.sandbox.runtime import SandboxError, safe_relative_path

BINDING_PREFIX = "skill__"
MAX_BINDINGS_PER_SKILL = 32
MAX_PARAMETERS = 24
MAX_ARGS = 64
MAX_VALUE = 4096
MAX_CONFIG_BYTES = 256 * 1024
_SKILL = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_NAME = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
_FLAG = re.compile(r"--[a-zA-Z0-9][a-zA-Z0-9_-]*")
_REFERENCE = re.compile(r"\$\{config\.([a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*)\}")
_SCALARS = {"string", "integer", "number", "boolean"}
_FILE_TYPES = {"context_file", "artifact"}
_LIMITS = {"min_length": "minLength", "max_length": "maxLength",
           "min_items": "minItems", "max_items": "maxItems",
           "minimum": "minimum", "maximum": "maximum"}


def is_skill_binding_name(name: str) -> bool:
    # Reserve the whole namespace, including malformed/inactive tool names.
    return isinstance(name, str) and name.startswith(BINDING_PREFIX)


def binding_name(skill: str, tool: str) -> str:
    if (not isinstance(skill, str) or not _SKILL.fullmatch(skill)
            or not isinstance(tool, str) or not _NAME.fullmatch(tool)):
        raise ValueError("Invalid skill tool binding name.")
    name = BINDING_PREFIX + skill.replace("-", "_") + "__" + tool
    if len(name) > 64:
        raise ValueError("Skill tool name exceeds 64 characters.")
    return name


SCRIPT_EXECUTION_MODES = frozenset({"generic_only", "both", "bindings_only"})


def script_tool_name(skill: str) -> str:
    """Stable per-skill identity, including for long valid skill names."""
    normalized = skill.replace("-", "_")
    name = BINDING_PREFIX + normalized + "__execute_script"
    if len(name) <= 64:
        return name
    # Extra separator distinguishes the long-name namespace from bindings.
    digest = hashlib.sha256(skill.encode("utf-8")).hexdigest()[:24]
    return BINDING_PREFIX + normalized[:12] + "__" + digest + "__execute_script"


def validate_script_execution(value: Any) -> dict:
    if not isinstance(value, dict) or len(value) > 100:
        raise ValueError("skills.script_execution must be a bounded skill table.")
    result = {}
    for skill, entry in value.items():
        if (not isinstance(skill, str) or len(skill) > 64 or not _SKILL.fullmatch(skill)
                or not isinstance(entry, dict) or set(entry) != {"mode"}
                or not isinstance(entry["mode"], str) or entry["mode"] not in SCRIPT_EXECUTION_MODES):
            raise ValueError("skills.script_execution requires a valid skill and mode.")
        result[skill] = dict(entry)
    return result


def merge_script_execution(base: dict, project: dict) -> dict:
    result = deepcopy(base)
    for skill, entry in project.items():
        previous = result.get(skill, {}).get("mode", "both")
        if previous != "both" and entry["mode"] != previous:
            raise ValueError("Project cannot replace a restrictive global skill execution mode.")
        result[skill] = dict(entry)
    return result


def _text(value: Any, *, limit: int = MAX_VALUE, nonempty: bool = True) -> bool:
    return (isinstance(value, str) and len(value) <= limit and "\x00" not in value
            and (not nonempty or bool(value.strip())))


def _path(value: Any) -> bool:
    try:
        safe_relative_path(value)
    except SandboxError:
        return False
    return True


def _table(value: Any, fields: set[str], label: str) -> dict:
    if not isinstance(value, dict) or set(value) - fields:
        raise ValueError(f"Invalid fields in {label}.")
    return value


def _finite(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _value_token(value: Any) -> str:
    if type(value) is bool:
        return "true" if value else "false"
    if _finite(value):
        result = str(value)
    elif _text(value, nonempty=False) and not value.startswith("-"):
        result = value
    else:
        raise ValueError("Invalid skill tool value; strings must not begin with '-'.")
    if len(result) > MAX_VALUE:
        raise ValueError("Skill tool argument is too long.")
    return result


def _parameter_arguments(p: dict, value: Any) -> tuple[list[str], list[dict]]:
    """Translate a schema-validated value, including configured defaults."""
    kind, flag = p["type"], p["flag"]
    if kind in _FILE_TYPES:
        if not _text(value):
            raise ValueError("Select an exact registered skill context or artifact reference.")
        return [flag, "/work/input/" + p["filename"]], [{"name": p["filename"], kind: value}]
    if kind == "boolean" and p.get("mode", "switch") == "switch":
        return ([flag] if value else []), []
    if kind == "array":
        tokens = [_value_token(int(v) if p["items"] == "integer" else v) for v in value]
        if p.get("mode", "extend") == "repeat":
            return [arg for token in tokens for arg in (flag, token)], []
        return [flag, *tokens], []
    return [flag, _value_token(int(value) if kind == "integer" else value)], []


def _parameter_schema(p: dict) -> dict:
    kind = p["type"]
    schema: dict[str, Any] = {"type": "string" if kind in _FILE_TYPES else kind}
    if kind == "array":
        schema["items"] = {"type": p["items"]}
        schema["minItems"] = 1
        schema["maxItems"] = MAX_ARGS
        if p["items"] == "string":
            schema["items"]["maxLength"] = MAX_VALUE
    elif schema["type"] == "string":
        schema["maxLength"] = MAX_VALUE
        if kind in _FILE_TYPES:
            schema["minLength"] = 1
    for key in ("description", "enum", "default"):
        if key in p:
            schema[key] = deepcopy(p[key])
    for key, target in _LIMITS.items():
        if key in p:
            schema[target] = p[key]
    return schema


def _validate_parameter(value: Any, label: str) -> dict:
    p = _table(value, {"type", "description", "required", "default", "flag",
                       "items", "mode", "filename", "enum", *_LIMITS}, label)
    kind = p.get("type")
    if not isinstance(kind, str) or kind not in _SCALARS | _FILE_TYPES | {"array"}:
        raise ValueError(f"{label} has an unsupported parameter type.")
    if "required" in p and type(p["required"]) is not bool:
        raise ValueError(f"{label}.required must be boolean.")
    if "description" in p and not _text(p["description"], limit=1024):
        raise ValueError(f"{label}.description must be bounded text.")
    flag = p.get("flag")
    if not isinstance(flag, str) or not _FLAG.fullmatch(flag) or len(flag) > 128:
        raise ValueError(f"{label}.flag must be a fixed long CLI option.")
    if kind == "array":
        items = p.get("items")
        if not isinstance(items, str) or items not in _SCALARS - {"boolean"}:
            raise ValueError(f"{label}.items must be string, integer or number.")
        if p.get("mode", "extend") not in ("extend", "repeat"):
            raise ValueError(f"{label}.mode must be extend or repeat.")
    elif kind == "boolean":
        if "items" in p or p.get("mode", "switch") not in ("switch", "value"):
            raise ValueError(f"{label} has invalid boolean settings.")
    elif "items" in p or "mode" in p:
        raise ValueError(f"{label} does not accept items or mode.")
    if kind in _FILE_TYPES:
        if not _path(p.get("filename")):
            raise ValueError(f"{label}.filename must be a fixed relative input path.")
    elif "filename" in p:
        raise ValueError(f"{label}.filename is only valid for file inputs.")
    allowed_limits = ({"min_items", "max_items"} if kind == "array" else
                      {"min_length", "max_length"} if kind == "string" or kind in _FILE_TYPES else
                      {"minimum", "maximum"} if kind in {"integer", "number"} else set())
    for key in set(p) & set(_LIMITS):
        v = p[key]
        if key not in allowed_limits:
            raise ValueError(f"{label}.{key} is not valid for this parameter type.")
        if key in {"minimum", "maximum"}:
            if not _finite(v):
                raise ValueError(f"{label}.{key} must be a finite number.")
        elif type(v) is not int or not 0 <= v <= (MAX_ARGS if kind == "array" else MAX_VALUE):
            raise ValueError(f"{label}.{key} is outside its supported range.")
    for low, high in (("minimum", "maximum"), ("min_length", "max_length"),
                      ("min_items", "max_items")):
        if low in p and high in p and p[low] > p[high]:
            raise ValueError(f"{label} has reversed bounds.")
    if kind == "array" and (p.get("min_items", 1) < 1 or p.get("max_items", MAX_ARGS) < 1):
        raise ValueError(f"{label} arrays must contain at least one item.")
    if "enum" in p and (kind not in _SCALARS or not isinstance(p["enum"], list)
                        or not 1 <= len(p["enum"]) <= 64):
        raise ValueError(f"{label}.enum requires a nonempty scalar enum.")
    schema = _parameter_schema(p)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError(f"{label} has an invalid parameter schema.") from exc
    # Check enum members against the underlying type/bounds, not just against themselves.
    validator = Draft202012Validator({k: v for k, v in schema.items() if k != "enum"})
    if any(not validator.is_valid(v) for v in p.get("enum", [])):
        raise ValueError(f"{label} has an invalid enum member.")
    if "default" in p and not Draft202012Validator(schema).is_valid(p["default"]):
        raise ValueError(f"{label} has an invalid default.")
    # Schema-valid values can still violate the argv adapter contract.
    # Check every configured value using precisely the runtime translation.
    for field, values in (("enum member", p.get("enum", [])),
                          ("default", [p["default"]] if "default" in p else [])):
        for value in values:
            try:
                _parameter_arguments(p, value)
            except ValueError as exc:
                raise ValueError(f"{label} has an invalid {field} for CLI argument mapping.") from exc
    return deepcopy(p)


def validate_skill_tools(value: Any) -> dict:
    """Validate TOML tables from either user or project configuration."""
    if not isinstance(value, dict) or len(value) > 100:
        raise ValueError("skills.tools must be a bounded table of skill names.")
    try:
        if len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_CONFIG_BYTES:
            raise ValueError("skills.tools exceeds its byte limit.")
    except (TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("skills.tools must contain finite JSON-compatible data.") from exc
    result = {}
    for skill, tools in value.items():
        if (not isinstance(skill, str) or not _SKILL.fullmatch(skill)
                or not isinstance(tools, dict) or len(tools) > MAX_BINDINGS_PER_SKILL):
            raise ValueError("Invalid skill tool table or too many tools per skill.")
        result[skill] = {}
        for name, entry in tools.items():
            label = binding_name(skill, name)
            if name == "execute_script":
                raise ValueError("execute_script is reserved for the per-skill script tool.")
            entry = _table(entry, {"description", "script", "args", "parameters"}, label)
            script = entry.get("script")
            if not _path(script) or not script.startswith("scripts/"):
                raise ValueError(f"{label}.script must be a fixed installed scripts/... path.")
            if not _text(entry.get("description"), limit=2048):
                raise ValueError(f"{label}.description must be nonempty bounded text.")
            args = entry.get("args", [])
            if (not isinstance(args, list) or len(args) > MAX_ARGS
                    or not all(_text(v, nonempty=False) for v in args)):
                raise ValueError(f"{label}.args must be a bounded string array.")
            for i, arg in enumerate(args):
                if "${" in arg and (not _REFERENCE.fullmatch(arg) or i == 0
                                     or not _FLAG.fullmatch(args[i - 1])):
                    raise ValueError(f"{label}: config references must be entire values after a fixed option.")
            parameters = entry.get("parameters", {})
            if not isinstance(parameters, dict) or len(parameters) > MAX_PARAMETERS:
                raise ValueError(f"{label}.parameters must be a bounded table.")
            normalized = {}
            flags = set()
            filenames = set()
            for param, definition in parameters.items():
                if not isinstance(param, str) or len(param) > 64 or not _NAME.fullmatch(param):
                    raise ValueError(f"{label} has an invalid parameter name.")
                p = _validate_parameter(definition, f"{label}.{param}")
                flag = p["flag"]
                if flag in flags or any(v == flag or v.startswith(flag + "=") for v in args):
                    raise ValueError(f"{label} has duplicate CLI options.")
                flags.add(flag)
                if "filename" in p:
                    filename = p["filename"].casefold()
                    if filename in filenames:
                        raise ValueError(f"{label} has duplicate input filenames.")
                    filenames.add(filename)
                normalized[param] = p
            result[skill][name] = {**deepcopy(entry), "args": list(args), "parameters": normalized}
    return result


def validate_disabled_skill_tools(value: Any) -> tuple[str, ...]:
    if (not isinstance(value, list) or len(value) > 3200
            or any(not is_skill_binding_name(v) or len(v) > 64
                   or not re.fullmatch(r"[a-z0-9_]+", v) for v in value)
            or len(set(value)) != len(value)):
        raise ValueError("skills.disabled_tools must list unique full skill tool names.")
    return tuple(value)


def merge_skill_tools(base: dict, project: dict) -> dict:
    """Atomic entries; never let a workspace shadow a global tool identity."""
    result = deepcopy(base)
    for skill, definitions in project.items():
        target = result.setdefault(skill, {})
        if set(target) & set(definitions):
            raise ValueError("Project skill tools cannot redefine a globally configured tool.")
        target.update(deepcopy(definitions))
    return validate_skill_tools(result)


def _resolve_args(args: list[str], config: dict) -> tuple[str, ...]:
    resolved = []
    for arg in args:
        match = _REFERENCE.fullmatch(arg)
        if match:
            value: Any = config
            for key in match[1].split("."):
                if not isinstance(value, dict) or key not in value:
                    raise ValueError("Missing skill configuration value for a tool binding.")
                value = value[key]
            if not isinstance(value, (str, int, float, bool)):
                raise ValueError("Skill tool config references require scalar values.")
            arg = _value_token(value)
        resolved.append(arg)
    return tuple(resolved)


@dataclass(frozen=True)
class SkillToolBinding:
    name: str
    skill: str
    script: str
    description: str
    args: tuple[str, ...]
    parameters: dict

    @classmethod
    def from_config(cls, skill: str, name: str, entry: dict, config: dict) -> SkillToolBinding:
        return cls(binding_name(skill, name), skill, entry["script"], entry["description"],
                   _resolve_args(entry["args"], config), deepcopy(entry["parameters"]))

    def schema(self) -> dict:
        return {"type": "object",
                "properties": {name: _parameter_schema(p) for name, p in self.parameters.items()},
                "required": [name for name, p in self.parameters.items() if p.get("required", False)],
                "additionalProperties": False}

    def tool(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                "parameters": self.schema()}}

    def script_arguments(self, arguments: dict) -> dict:
        # Validate in the host regardless of model/provider support for schemas.
        if not isinstance(arguments, dict) or not Draft202012Validator(self.schema()).is_valid(arguments):
            raise ValueError("Invalid skill tool arguments; use the advertised parameter schema.")
        args = list(self.args)
        inputs = []
        for name, p in self.parameters.items():
            if name not in arguments and "default" not in p:
                continue
            value = arguments[name] if name in arguments else p["default"]
            parameter_args, parameter_inputs = _parameter_arguments(p, value)
            args.extend(parameter_args)
            inputs.extend(parameter_inputs)
            if len(args) > MAX_ARGS:
                raise ValueError("Skill tool argument count exceeds the sandbox limit.")
        return {"skill": self.skill, "script": self.script, "args": args, "inputs": inputs}
