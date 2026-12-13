"""Agent-facing adapters for the generic sandbox runtime.

The model can choose neither a runtime nor a host command. Inputs become
bounded byte snapshots and outputs become registered session artifacts.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from cli_agent.sandbox.runtime import (
    MAX_FILE_BYTES, MAX_FILES, MAX_TRANSFER_BYTES,
    DockerBackend, SandboxError, SandboxRuntime, safe_relative_path,
)
from cli_agent.security.filesystem_security import (
    path_entry_is_symlink_or_reparse, read_bounded_regular_file,
)
from cli_agent.settings.sandbox_config import SandboxConfig
from cli_agent.settings.skill_bindings import SkillToolBinding, is_skill_binding_name, script_tool_name
from cli_agent.security.audit import record_security_event

EXECUTE_SKILL_SCRIPT = "agent__execute_skill_script"  # Reserved legacy/internal deterministic Flow spelling.
EXECUTE_CODE = "agent__execute_code"
EXECUTE_PYTHON = "agent__execute_python"  # Reserved legacy spelling; not offered.
SANDBOX_TOOL_NAMES = frozenset({EXECUTE_SKILL_SCRIPT, EXECUTE_CODE, EXECUTE_PYTHON})
def is_sandbox_tool_name(name: str) -> bool:
    return name in SANDBOX_TOOL_NAMES or is_skill_binding_name(name)


MAX_ARGUMENTS = 64
MAX_CODE_BYTES = 64_000
MAX_INPUTS = 64


class SandboxInputError(SandboxError):
    """Model-facing validation error; raise only with fixed, public guidance."""


def _input_path(value: Any, message: str) -> str:
    # Only for explicit model-supplied paths, never host-derived paths.
    try:
        return safe_relative_path(value)
    except SandboxError:
        raise SandboxInputError(message) from None

_INPUTS = {
    "type": "array", "maxItems": MAX_INPUTS,
    "description": "Explicit input files placed under /work/input. Each needs a relative name and exactly one source: artifact (previous registered artifact reference), text (inline UTF-8), or workspace_path (only with authorized OS read access).",
    "items": {
        "type": "object",
        "properties": {"name": {"type": "string"}, "artifact": {"type": "string"},
                       "text": {"type": "string"}, "workspace_path": {"type": "string"}},
        "required": ["name"], "additionalProperties": False,
    },
}


def _tool(name, description, properties):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {**properties, "inputs": _INPUTS},
                       "required": list(properties), "additionalProperties": False},
    }}


_LANGUAGE = {"type": "string", "description": "Administrator-configured interpreter language"}
_ARGS = {"type": "array", "items": {"type": "string"}, "maxItems": MAX_ARGUMENTS}
SKILL_SCRIPT_TOOL = _tool(
    EXECUTE_SKILL_SCRIPT,
    "Run an installed script from an active administrator-authorized skill. The script path is relative to the skill root and must include the scripts/ prefix (e.g. scripts/run.py, not run.py). Skill files are under /work/skill, inputs under /work/input; write results to /output. Language is inferred from .py, .js, .cjs, .mjs, .sh or .bash unless explicitly supplied.",
    {"skill": {"type": "string"}, "script": {"type": "string", "description": "Path relative to the skill root, INCLUDING the scripts/ prefix; e.g. scripts/run.py (not run.py or /work/skill/scripts/run.py)."},
     "args": _ARGS},
)
SKILL_SCRIPT_TOOL["function"]["parameters"]["properties"]["language"] = _LANGUAGE
# Only installed scripts can import registered context data directly.
_context_inputs = copy.deepcopy(_INPUTS)
_context_inputs["description"] += " Alternatively context_file selects an exact registered context label of the selected skill."
_context_inputs["items"]["properties"]["context_file"] = {"type": "string"}
SKILL_SCRIPT_TOOL["function"]["parameters"]["properties"]["inputs"] = _context_inputs
CODE_TOOL = _tool(
    EXECUTE_CODE,
    "Execute generated code with an approved language in the selected active skill's sandbox. Omit skill only when a general interpreter is authorized. Inputs are under /work/input; write files to /output. No direct host paths. Generated code is always offline; network-enabled skills are not eligible. Print concise results.",
    {"language": _LANGUAGE, "code": {"type": "string"}},
)
CODE_TOOL["function"]["parameters"]["properties"].update({"skill": {"type": "string"}, "args": _ARGS})
_SUFFIX_LANGUAGES = {".py": "python", ".js": "javascript", ".cjs": "javascript",
                     ".mjs": "javascript", ".sh": "bash", ".bash": "bash"}
_LANGUAGE_SUFFIXES = {"python": ".py", "javascript": ".cjs", "bash": ".sh"}


def _argv(config, language: str, script: str, args: Any) -> list[str]:
    if not isinstance(language, str) or language not in config.language_interpreters():
        raise SandboxError("Language is not authorized for this runtime.")
    if not isinstance(args, list) or len(args) > MAX_ARGUMENTS or any(
        not isinstance(arg, str) or len(arg) > 4096 or "\x00" in arg for arg in args
    ):
        raise SandboxInputError("args must be an array of at most 64 strings, each at most 4096 characters and without NUL.")
    return [config.language_interpreters()[language],
            *(["-B", "-u"] if language == "python" else []), script, *args]


def _read_pinned(path: Path, limit: int) -> bytes:
    return read_bounded_regular_file(
        Path(path.anchor), str(Path(*path.parts[1:])), max_bytes=limit,
    )


def snapshot_skill(root: Path) -> dict[str, bytes]:
    """Copy only the installed skill tree, including binary assets, without links."""
    files: dict[str, bytes] = {}
    total = entries = 0

    def onerror(exc):
        raise exc

    for directory, dirs, names in os.walk(root, followlinks=False, onerror=onerror):
        directory = Path(directory)
        for name in sorted(dirs + names):
            entries += 1
            if entries > MAX_FILES:
                raise SandboxError("Skill snapshot has too many entries.")
            target = directory / name
            relative = safe_relative_path(target.relative_to(root).as_posix())
            if path_entry_is_symlink_or_reparse(target):
                raise SandboxError("Skill snapshot must not contain links.")
            if name in dirs:
                continue
            if total >= MAX_TRANSFER_BYTES:
                raise SandboxError("Skill snapshot exceeds quota.")
            payload = _read_pinned(target, min(MAX_FILE_BYTES, MAX_TRANSFER_BYTES - total))
            total += len(payload)
            files["skill/" + relative] = payload
    return files


class SandboxTools:
    def __init__(self, policy: SandboxConfig, *, allow_interpreter: bool = True,
                 runtime: SandboxRuntime | None = None):
        self.policy = policy
        self.allow_interpreter = allow_interpreter
        self.runtime = runtime or SandboxRuntime(DockerBackend(
            policy.docker_executable, backend=policy.backend,
            wsl_distribution=policy.wsl_distribution, wsl_executable=policy.wsl_executable,
        ))

    def tools(self, active_skills: dict, *, bindings: tuple[SkillToolBinding, ...] = (),
              generic_skills: frozenset[str] | None = None,
              code_skills: frozenset[str] | None = None) -> list[dict]:
        if not self.policy.enabled:
            return []
        result = []
        mapped = {name: runtime for name in active_skills
                  if (runtime := self.policy.skill_runtime(name)) is not None}
        general = self.policy.runtime(self.policy.code_interpreter) if (
            self.allow_interpreter and self.policy.code_interpreter
        ) else None
        # A network grant disqualifies the effective skill runtime from generated code.
        offline = {name: runtime for name, runtime in mapped.items()
                   if not runtime.network_enabled and (code_skills is None or name in code_skills)}
        if general is not None and general.network_enabled:
            general = None
        def describe_environments(environments, general_runtime=None):
            entries = [f"{name}: {', '.join(sorted(rt.language_interpreters()))}"
                       for name, rt in sorted(environments.items())]
            if general_runtime is not None:
                entries.append("General (omit skill): "
                               + ", ".join(sorted(general_runtime.language_interpreters())))
            return " Available execution environments: " + "; ".join(entries) + "."
        allowed_generic = mapped.keys() if generic_skills is None else generic_skills
        for skill, runtime in sorted(mapped.items()):
            if skill not in allowed_generic:
                continue
            tool = copy.deepcopy(SKILL_SCRIPT_TOOL)
            function = tool["function"]
            function["name"] = script_tool_name(skill)
            function["description"] += f" Fixed skill: {skill}. " + (
                "Network-enabled; user approval required." if runtime.network_enabled else "Offline.")
            parameters = function["parameters"]
            parameters["properties"].pop("skill")
            parameters["required"].remove("skill")
            parameters["properties"]["language"]["enum"] = sorted(runtime.language_interpreters())
            result.append(tool)
        for binding in bindings:
            if self._binding_available(binding, mapped):
                tool = binding.tool()
                if mapped[binding.skill].network_enabled:
                    tool["function"]["description"] += " Network-enabled sandbox; user approval required."
                result.append(tool)
        if offline or general:
            tool = copy.deepcopy(CODE_TOOL)
            tool["function"]["description"] += describe_environments(offline, general)
            parameters = tool["function"]["parameters"]
            properties = parameters["properties"]
            if offline:
                properties["skill"]["enum"] = sorted(offline)
            else:
                properties.pop("skill")
            if general is None:
                parameters["required"].append("skill")
            runtimes = list(offline.values()) + ([general] if general else [])
            properties["language"]["enum"] = sorted({lang for rt in runtimes
                                                        for lang in rt.language_interpreters()})
            result.append(tool)
        return result

    @staticmethod
    def _binding_available(binding: SkillToolBinding, mapped: dict) -> bool:
        runtime = mapped.get(binding.skill)
        language = _SUFFIX_LANGUAGES.get(Path(binding.script).suffix)
        return runtime is not None and language in runtime.language_interpreters()

    @staticmethod
    def _workspace_input(agent, source: str, limit: int) -> bytes:
        # Importing workspace files is a read capability, not a way around
        # OS tool availability, excluded paths or flow allowlists.
        if (agent.workspace_access not in {"read", "write"}
                or "os" not in getattr(agent, "_active_servers", set())
                or not any(server.built_in and server.name == "os" for server in agent.mcp_servers)
                or not agent._tool_is_enabled("os__read_file")
                or not any(t["function"]["name"] == "os__read_file"
                           for t in agent._server_tools.get("os", []))):
            raise SandboxError("Workspace imports require enabled OS read access.")
        safe_relative_path(source)
        workspace = agent._result_artifacts.workspace
        path = workspace.resolve_readable_file(source, direct=True)
        config_file = getattr(agent, "config_file", None)
        if config_file is not None and Path(config_file).expanduser().resolve() == path:
            raise SandboxError("Protected configuration file.")
        return _read_pinned(path, limit)

    def _inputs(self, agent, raw: Any, files: dict[str, bytes], *, context_skill: str | None = None) -> None:
        if not isinstance(raw, list) or len(raw) > MAX_INPUTS:
            raise SandboxInputError("inputs must be an array of at most 64 input objects.")
        total = sum(map(len, files.values()))
        for item in raw:
            if not isinstance(item, dict) or set(item) - {"name", "artifact", "text", "workspace_path", "context_file"}:
                raise SandboxInputError("Each input must be an object with name and one of text, artifact, workspace_path or context_file.")
            name = "input/" + _input_path(item.get("name"), "Input name must be a safe relative file path; no absolute paths or traversal.")
            sources = set(item) - {"name"}
            if len(sources) != 1 or name in files:
                raise SandboxInputError("Each input needs a unique name and exactly one of text, artifact, workspace_path or context_file.")
            if len(files) >= MAX_FILES:
                raise SandboxError("Sandbox file quota exceeded.")
            source = sources.pop()
            value = item[source]
            if not isinstance(value, str):
                raise SandboxInputError("Input source values must be strings.")
            if total >= MAX_TRANSFER_BYTES:
                raise SandboxError("Sandbox transfer quota exceeded.")
            limit = min(MAX_FILE_BYTES, MAX_TRANSFER_BYTES - total)
            if source == "artifact":
                scope = getattr(agent, "_sub_run_artifact_refs", None)
                if scope is not None and value not in scope:
                    raise SandboxError("Artifact was not delegated or produced in this sub-run.")
                payload = agent._result_artifacts.read_registered(value)
            elif source == "workspace_path":
                payload = self._workspace_input(agent, value, limit)
            elif source == "context_file":
                if context_skill is None:
                    raise SandboxInputError("context_file requires an installed skill script.")
                try:
                    payload = agent._skills.context_content(context_skill, value).encode("utf-8")
                except ValueError:
                    raise SandboxInputError("Use an exact context resource name from the selected active skill.") from None
            else:
                if len(value) > limit:
                    raise SandboxError("Inline input exceeds quota.")
                payload = value.encode("utf-8")
            if len(payload) > limit:
                raise SandboxError("Sandbox input exceeds quota.")
            total += len(payload)
            files[name] = payload

    async def call(self, agent, name: str, arguments: dict, *,
                   skill_snapshot: dict[str, bytes] | None = None) -> str:
        # The legacy name is reserved and never model-callable. Only the
        # deterministic host Flow adapter can pass an installed frozen snapshot.
        visible_name = name
        approval_args = arguments
        manager = agent._skills
        if not isinstance(arguments, dict):
            raise SandboxInputError("Tool arguments must be an object.")
        if skill_snapshot is not None:
            if name != EXECUTE_SKILL_SCRIPT:
                raise SandboxError("Frozen snapshot is only for native Flow scripts.")
            skill = arguments.get("skill")
            if not isinstance(skill, str) or skill not in manager.active:
                raise SandboxError("Activate the skill first.")
            visible_name = script_tool_name(skill)
            approval_args = {k: v for k, v in arguments.items() if k != "skill"}
        else:
            generic = manager.generic_script_skills()
            offered = {t["function"]["name"] for t in self.tools(
                manager.active, bindings=manager.tool_bindings(), generic_skills=generic,
                code_skills=manager.generated_code_skills())}
            if name not in offered or (hasattr(agent, "_tool_is_enabled") and not agent._tool_is_enabled(name)):
                raise SandboxError("Sandbox tool is not authorized.")
            selected = next((skill for skill in generic if script_tool_name(skill) == name), None)
            if selected is not None:
                if "skill" in arguments:
                    raise SandboxInputError("The skill is fixed by this tool name; omit skill.")
                arguments = {**arguments, "skill": selected}
                name = EXECUTE_SKILL_SCRIPT
            elif is_skill_binding_name(name):
                binding = next((b for b in manager.tool_bindings() if b.name == name), None)
                if binding is None:
                    raise SandboxError("Skill tool is not authorized.")
                try:
                    arguments = binding.script_arguments(arguments)
                except ValueError:
                    raise SandboxInputError("Invalid skill tool arguments; use the advertised schema, exact input references and values that cannot be mistaken for CLI options.") from None
                # Show resolved argv and explicit inputs to the trusted
                # approval callback, rather than hiding static binding args.
                approval_args = arguments
                name = EXECUTE_SKILL_SCRIPT
        if name == EXECUTE_SKILL_SCRIPT:
            if set(arguments) - {"skill", "script", "args", "inputs", "language"} or not {"skill", "script", "args"} <= set(arguments):
                raise SandboxInputError("Provide skill, script and args; optional fields are inputs and language.")
            skill, script, args = arguments["skill"], arguments["script"], arguments["args"]
            if not isinstance(skill, str) or skill not in agent._skills.active:
                raise SandboxError("Activate the skill first.")
            script = _input_path(script, "script must be a safe relative path including scripts/; no absolute paths or traversal.")
            if not script.startswith("scripts/"):
                raise SandboxInputError("script must be relative to the skill root and include the scripts/ prefix, e.g. scripts/run.py (not run.py).")
            config = self.policy.skill_runtime(skill)
            if config is None:
                raise SandboxError("No approved runtime for this skill.")
            language = arguments.get("language", _SUFFIX_LANGUAGES.get(Path(script).suffix))
            argv = _argv(config, language, "/work/skill/" + script, args)
            # Only a trusted host adapter may supply a frozen snapshot.
            files = (dict(skill_snapshot) if skill_snapshot is not None
                     else snapshot_skill(agent._skills.catalog[skill].root))
            if "skill/" + script not in files:
                raise SandboxInputError("No such installed script in the selected authorized skill; use the exact scripts/... path from its instructions.")
        elif name == EXECUTE_CODE:
            if set(arguments) - {"code", "language", "skill", "args", "inputs"} or not {"code", "language"} <= set(arguments):
                raise SandboxInputError("Provide code and language; optional fields are skill, args and inputs.")
            code, language = arguments["code"], arguments["language"]
            if not isinstance(code, str) or len(code) > MAX_CODE_BYTES:
                raise SandboxError("Code exceeds quota.")
            payload = code.encode("utf-8")
            if len(payload) > MAX_CODE_BYTES:
                raise SandboxError("Code exceeds quota.")
            skill = arguments.get("skill")
            if "skill" in arguments:
                if not isinstance(skill, str) or skill not in agent._skills.active:
                    raise SandboxError("Activate the skill first.")
                config = self.policy.skill_runtime(skill)
                if config is None:
                    raise SandboxError("No approved runtime for this skill.")
                if config.network_enabled:
                    raise SandboxError("Generated code is not allowed for network-enabled skills.")
                if skill not in manager.generated_code_skills():
                    raise SandboxError("Generated code cannot access a bindings-only skill.")
                files = snapshot_skill(agent._skills.catalog[skill].root)
            else:
                if not self.allow_interpreter or not self.policy.code_interpreter:
                    raise SandboxError("General code execution is not authorized.")
                config = self.policy.runtime(self.policy.code_interpreter)
                if config.network_enabled:
                    raise SandboxError("Generated code requires an offline runtime.")
                files = {}
            if not isinstance(language, str):
                raise SandboxInputError("language must be a string from the advertised execution environments.")
            script = "main" + _LANGUAGE_SUFFIXES.get(language, ".code")
            argv = _argv(config, language, "/work/" + script, arguments.get("args", []))
            files[script] = payload
        else:
            raise SandboxError("Unknown sandbox tool.")
        self._inputs(agent, arguments.get("inputs", []), files,
                     context_skill=skill if name == EXECUTE_SKILL_SCRIPT else None)
        if config.network_enabled:
            # Authorization and all input checks precede approval; no network
            # action is taken until the exact visible tool is approved.
            if visible_name in getattr(agent, "_session_approved_tools", ()):
                record_security_event(agent, "tool_approval", "session", identifier=visible_name)
            else:
                approve = getattr(agent, "_approve_tool_call", None)
                if approve is None or not await approve(visible_name, approval_args):
                    raise SandboxInputError("Network-enabled skill execution was not approved. Do not retry without explicit user approval.")
        result = await self.runtime.execute(config, argv, files)
        identifiers = agent._result_artifacts.save_binary_batch(result.files)
        scope = getattr(agent, "_sub_run_artifact_refs", None)
        if scope is not None:
            scope.update(identifiers.values())
        return json.dumps({
            "status": "success" if result.exit_code == 0 else "failed",
            "exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr,
            "artifacts": [{"name": filename, "artifact": reference, "size": len(result.files[filename])}
                          for filename, reference in identifiers.items()],
        }, ensure_ascii=False)
