"""Machine-wide, opt-in sandbox policy. Never sourced from project config."""
from __future__ import annotations

import re
import sys
from pathlib import Path
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RuntimeConfig:
    name: str
    image: str
    interpreter: str = "/usr/local/bin/python"
    timeout_seconds: int = 60
    memory_mb: int = 512
    cpus: float = 1.0
    pids: int = 64
    storage_mb: int = 64


@dataclass(frozen=True)
class SandboxConfig:
    enabled: bool = False
    runtimes: tuple[RuntimeConfig, ...] = ()
    skills: tuple[tuple[str, str], ...] = ()
    code_interpreter: str | None = None
    docker_executable: str = (r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"
                              if sys.platform == "win32" else "/usr/bin/docker")

    def runtime(self, name: str) -> RuntimeConfig:
        for runtime in self.runtimes:
            if runtime.name == name:
                return runtime
        raise ValueError("Unknown sandbox runtime.")

    def skill_runtime(self, skill: str) -> RuntimeConfig | None:
        if not self.enabled:
            return None
        name = dict(self.skills).get(skill)
        return self.runtime(name) if name else None


def _table(value: Any, allowed: set[str], label: str) -> dict:
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError(f"{label} contains invalid options.")
    return value


def _name(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value)) and len(value) <= 64


def _int(value: Any, low: int, high: int, label: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label} must be an integer in [{low}, {high}].")
    return value


def parse_sandbox_config(value: Any) -> SandboxConfig:
    values = _table(value, {"enabled", "runtimes", "skills", "code_interpreter", "docker_executable"}, "sandbox")
    enabled = values.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("sandbox.enabled must be boolean.")
    raw_runtimes = values.get("runtimes", {})
    if not isinstance(raw_runtimes, dict) or len(raw_runtimes) > 32:
        raise ValueError("sandbox.runtimes must be a table of at most 32 runtimes.")
    runtimes = []
    for name, raw in raw_runtimes.items():
        if not _name(name):
            raise ValueError("Invalid sandbox runtime name.")
        label = f"sandbox.runtimes.{name}"
        raw = _table(raw, {"image", "interpreter", "timeout_seconds", "memory_mb", "cpus", "pids", "storage_mb"}, label)
        image = raw.get("image")
        if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ValueError(f"{label}.image must be a complete local image ID.")
        interpreter = raw.get("interpreter", "/usr/local/bin/python")
        if not isinstance(interpreter, str) or not re.fullmatch(r"/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+", interpreter) or any(
            part in {".", ".."} for part in interpreter.split("/")
        ):
            raise ValueError(f"{label}.interpreter must be an absolute container executable path.")
        cpus = raw.get("cpus", 1.0)
        if type(cpus) not in (int, float) or not 0.1 <= cpus <= 8:
            raise ValueError(f"{label}.cpus must be in [0.1, 8].")
        runtimes.append(RuntimeConfig(
            name, image, interpreter,
            _int(raw.get("timeout_seconds", 60), 1, 600, label + ".timeout_seconds"),
            _int(raw.get("memory_mb", 512), 64, 8192, label + ".memory_mb"),
            float(cpus), _int(raw.get("pids", 64), 8, 512, label + ".pids"),
            _int(raw.get("storage_mb", 64), 16, 512, label + ".storage_mb"),
        ))
    mappings = values.get("skills", {})
    if not isinstance(mappings, dict) or len(mappings) > 100:
        raise ValueError("sandbox.skills must be a table of at most 100 skill mappings.")
    for skill, runtime in mappings.items():
        if not _name(skill) or not isinstance(runtime, str) or runtime not in raw_runtimes:
            raise ValueError("Invalid sandbox skill runtime mapping.")
    interpreter = values.get("code_interpreter")
    if interpreter is not None and (not isinstance(interpreter, str) or interpreter not in raw_runtimes):
        raise ValueError("sandbox.code_interpreter must name an approved runtime.")
    executable = values.get("docker_executable", SandboxConfig().docker_executable)
    if (not isinstance(executable, str) or "\x00" in executable
            or not Path(executable).is_absolute() or ".." in Path(executable).parts):
        raise ValueError("sandbox.docker_executable must be an absolute local executable path.")
    return SandboxConfig(enabled, tuple(runtimes), tuple(mappings.items()), interpreter, executable)
