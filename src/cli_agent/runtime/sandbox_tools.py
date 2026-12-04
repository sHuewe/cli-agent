"""Agent-facing adapters for the generic sandbox runtime.

The model can choose neither a runtime nor a host command. Inputs become
bounded byte snapshots and outputs become registered session artifacts.
"""
from __future__ import annotations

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

EXECUTE_SKILL_SCRIPT = "agent__execute_skill_script"
EXECUTE_PYTHON = "agent__execute_python"
SANDBOX_TOOL_NAMES = frozenset({EXECUTE_SKILL_SCRIPT, EXECUTE_PYTHON})
MAX_ARGUMENTS = 64
MAX_CODE_BYTES = 64_000
MAX_INPUTS = 64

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


SKILL_SCRIPT_TOOL = _tool(
    EXECUTE_SKILL_SCRIPT,
    "Run an installed Python script from an active, administrator-authorized skill in an offline container. Skill files are under /work/skill, inputs under /work/input; write result files to /output. Outputs are registered artifacts. No direct host paths or network.",
    {"skill": {"type": "string"}, "script": {"type": "string", "description": "Path under scripts/, ending in .py"},
     "args": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_ARGUMENTS}},
)
PYTHON_TOOL = _tool(
    EXECUTE_PYTHON,
    "Execute generated Python in the administrator-approved offline sandbox. Inputs are under /work/input; write files to /output for artifact registration. No direct host paths or network. Print concise results.",
    {"code": {"type": "string"}},
)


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

    def tools(self, active_skills: dict) -> list[dict]:
        if not self.policy.enabled:
            return []
        result = []
        if any(self.policy.skill_runtime(name) is not None for name in active_skills):
            result.append(SKILL_SCRIPT_TOOL)
        if self.allow_interpreter and self.policy.code_interpreter:
            result.append(PYTHON_TOOL)
        return result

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

    def _inputs(self, agent, raw: Any, files: dict[str, bytes]) -> None:
        if not isinstance(raw, list) or len(raw) > MAX_INPUTS:
            raise SandboxError("Invalid sandbox input list.")
        total = sum(map(len, files.values()))
        for item in raw:
            if not isinstance(item, dict) or set(item) - {"name", "artifact", "text", "workspace_path"}:
                raise SandboxError("Invalid sandbox input.")
            name = "input/" + safe_relative_path(item.get("name"))
            sources = set(item) - {"name"}
            if len(sources) != 1 or name in files or len(files) >= MAX_FILES:
                raise SandboxError("Each input needs a unique name and one source.")
            source = sources.pop()
            value = item[source]
            if not isinstance(value, str) or total >= MAX_TRANSFER_BYTES:
                raise SandboxError("Invalid sandbox input value.")
            limit = min(MAX_FILE_BYTES, MAX_TRANSFER_BYTES - total)
            if source == "artifact":
                payload = agent._result_artifacts.read_registered(value)
            elif source == "workspace_path":
                payload = self._workspace_input(agent, value, limit)
            else:
                if len(value) > limit:
                    raise SandboxError("Inline input exceeds quota.")
                payload = value.encode("utf-8")
            if len(payload) > limit:
                raise SandboxError("Sandbox input exceeds quota.")
            total += len(payload)
            files[name] = payload

    async def call(self, agent, name: str, arguments: dict) -> str:
        if name not in {t["function"]["name"] for t in self.tools(agent._skills.active)}:
            raise SandboxError("Sandbox tool is not authorized.")
        if name == EXECUTE_SKILL_SCRIPT:
            if set(arguments) - {"skill", "script", "args", "inputs"} or not {"skill", "script", "args"} <= set(arguments):
                raise SandboxError("Invalid skill script arguments.")
            skill, script, args = arguments["skill"], arguments["script"], arguments["args"]
            if not isinstance(skill, str) or skill not in agent._skills.active:
                raise SandboxError("Activate the skill first.")
            script = safe_relative_path(script)
            if not script.startswith("scripts/") or not script.endswith(".py"):
                raise SandboxError("Only installed Python scripts under scripts/ are supported.")
            if not isinstance(args, list) or len(args) > MAX_ARGUMENTS or any(
                not isinstance(arg, str) or len(arg) > 4096 or "\x00" in arg for arg in args
            ):
                raise SandboxError("Invalid skill script argv.")
            config = self.policy.skill_runtime(skill)
            if config is None:
                raise SandboxError("No approved runtime for this skill.")
            files = snapshot_skill(agent._skills.catalog[skill].root)
            if "skill/" + script not in files:
                raise SandboxError("Unknown installed skill script.")
            argv = [config.interpreter, "-B", "-u", "/work/skill/" + script, *args]
        elif name == EXECUTE_PYTHON:
            if set(arguments) - {"code", "inputs"} or "code" not in arguments:
                raise SandboxError("Invalid Python arguments.")
            code = arguments["code"]
            if not isinstance(code, str) or len(code) > MAX_CODE_BYTES:
                raise SandboxError("Python source exceeds quota.")
            payload = code.encode("utf-8")
            if len(payload) > MAX_CODE_BYTES:
                raise SandboxError("Python source exceeds quota.")
            config = self.policy.runtime(self.policy.code_interpreter)
            files = {"main.py": payload}
            argv = [config.interpreter, "-B", "-u", "/work/main.py"]
        else:
            raise SandboxError("Unknown sandbox tool.")
        self._inputs(agent, arguments.get("inputs", []), files)
        result = await self.runtime.execute(config, argv, files)
        identifiers = agent._result_artifacts.save_binary_batch(result.files)
        return json.dumps({
            "status": "success" if result.exit_code == 0 else "failed",
            "exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr,
            "artifacts": [{"name": filename, "artifact": reference, "size": len(result.files[filename])}
                          for filename, reference in identifiers.items()],
        }, ensure_ascii=False)
