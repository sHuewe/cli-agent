"""Machine-wide, opt-in sandbox policy. Never sourced from project config."""
from __future__ import annotations

import re
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit
from dataclasses import dataclass, field, replace
from typing import Any

import httpx
from cli_agent.security.tls import TlsTrustRule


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
    interpreters: tuple[tuple[str, str], ...] = ()
    # Effective per-execution policy; not accepted in runtime TOML tables.
    network_enabled: bool = False
    profile: str | None = None

    def language_interpreters(self) -> dict[str, str]:
        return dict(self.interpreters) if self.interpreters else {"python": self.interpreter}


@dataclass(frozen=True)
class RemoteSandboxConfig:
    url: str
    ca_file: str
    token_file: str
    trust: TlsTrustRule = field(init=False, repr=False)
    token: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        try:
            if not isinstance(self.url, str) or len(self.url) > 2048:
                raise ValueError
            target = urlsplit(self.url)
            if (target.scheme != "https" or not target.hostname
                    or target.username is not None or target.password is not None
                    or target.port == 0 or target.path != "/v1/execute"
                    or any(c in self.url for c in "?#\\")
                    or any(ord(c) <= 32 or ord(c) >= 127 for c in self.url)):
                raise ValueError
            parsed = httpx.URL(self.url)
            if parsed.host != target.hostname or parsed.path != target.path:
                raise ValueError
        except (ValueError, httpx.InvalidURL):
            raise ValueError("sandbox.remote.url must be an HTTPS URL ending in /v1/execute without credentials, query or fragment.") from None
        trust = TlsTrustRule(target.hostname, self.ca_file, False)
        if not isinstance(self.token_file, str) or not Path(self.token_file).is_absolute():
            raise ValueError("sandbox.remote.token_file must be an absolute path.")
        try:
            path = Path(self.token_file)
            if not path.is_file():
                raise ValueError
            with path.open("rb") as stream:
                raw = stream.read(1025)
            if len(raw) > 1024:
                raise ValueError
            token = raw.decode("ascii").strip()
            if not re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", token):
                raise ValueError
        except (OSError, ValueError):
            raise ValueError("Invalid sandbox remote bearer token file.") from None
        object.__setattr__(self, "trust", trust)
        object.__setattr__(self, "token", token)


@dataclass(frozen=True)
class SandboxConfig:
    enabled: bool = False
    runtimes: tuple[RuntimeConfig, ...] = ()
    skills: tuple[tuple[str, str], ...] = ()
    code_interpreter: str | None = None
    docker_executable: str = (r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"
                              if sys.platform == "win32" else "/usr/bin/docker")

    backend: str = "docker"
    wsl_distribution: str | None = None
    wsl_executable: str | None = None
    network_enabled_skills: tuple[str, ...] = ()
    remote: RemoteSandboxConfig | None = None

    def runtime(self, name: str) -> RuntimeConfig:
        for runtime in self.runtimes:
            if runtime.name == name:
                return runtime
        raise ValueError("Unknown sandbox runtime.")

    def skill_runtime(self, skill: str) -> RuntimeConfig | None:
        if not self.enabled:
            return None
        name = dict(self.skills).get(skill)
        if not name:
            return None
        return replace(self.runtime(name), network_enabled=skill in self.network_enabled_skills)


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


def _host_platform() -> str:
    return sys.platform


def _absolute_executable(value: Any, *, windows: bool, label: str) -> str:
    path_type = PureWindowsPath if windows else PurePosixPath
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise ValueError(f"{label} must be an absolute local executable path.")
    path = path_type(value)
    if (not path.is_absolute() or ".." in path.parts
            or (windows and not re.fullmatch(r"[A-Za-z]:", path.drive))
            or (not windows and ("\\" in value or ":" in value))):
        raise ValueError(f"{label} must be an absolute local executable path.")
    return str(path)


def resolve_docker_settings(
    backend: Any, docker_executable: Any = None,
    wsl_distribution: Any = None, wsl_executable: Any = None,
) -> tuple[str, str | None, str | None]:
    """Resolve and validate the trusted local transport without probing/fallback."""
    windows = _host_platform() == "win32"
    if backend not in ("docker", "docker-wsl"):
        raise ValueError("sandbox.backend must be 'docker' or 'docker-wsl'.")
    if backend == "docker-wsl":
        if not windows:
            raise ValueError("sandbox.backend docker-wsl requires a Windows host.")
        if (not isinstance(wsl_distribution, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,127}", wsl_distribution)
                or wsl_distribution.endswith(" ")):
            raise ValueError("sandbox.wsl_distribution must explicitly name a WSL distribution.")
        docker = _absolute_executable(
            "/usr/bin/docker" if docker_executable is None else docker_executable,
            windows=False, label="sandbox.docker_executable",
        )
        launcher = _absolute_executable(
            r"C:\Windows\System32\wsl.exe" if wsl_executable is None else wsl_executable,
            windows=True, label="sandbox.wsl_executable",
        )
        return docker, wsl_distribution, launcher
    if wsl_distribution is not None or wsl_executable is not None:
        raise ValueError("sandbox WSL options require backend='docker-wsl'.")
    default = (r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"
               if windows else "/usr/bin/docker")
    return _absolute_executable(
        default if docker_executable is None else docker_executable,
        windows=windows, label="sandbox.docker_executable",
    ), None, None


def parse_sandbox_config(value: Any) -> SandboxConfig:
    values = _table(value, {"enabled", "runtimes", "skills", "network_enabled_skills", "code_interpreter", "docker_executable", "backend", "wsl_distribution", "wsl_executable", "remote"}, "sandbox")
    enabled = values.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("sandbox.enabled must be boolean.")
    backend = values.get("backend", "docker")
    remote = None
    if backend == "remote":
        if any(key in values for key in ("docker_executable", "wsl_distribution", "wsl_executable")):
            raise ValueError("Remote sandbox cannot specify local Docker options.")
        settings = _table(values.get("remote"), {"url", "ca_file", "token_file"}, "sandbox.remote")
        if set(settings) != {"url", "ca_file", "token_file"}:
            raise ValueError("sandbox.remote requires url, ca_file and token_file.")
        remote = RemoteSandboxConfig(**settings)
    elif "remote" in values:
        raise ValueError("sandbox.remote requires backend='remote'.")
    raw_runtimes = values.get("runtimes", {})
    if not isinstance(raw_runtimes, dict) or len(raw_runtimes) > 32:
        raise ValueError("sandbox.runtimes must be a table of at most 32 runtimes.")
    runtimes = []
    for name, raw in raw_runtimes.items():
        if not _name(name):
            raise ValueError("Invalid sandbox runtime name.")
        label = f"sandbox.runtimes.{name}"
        raw = _table(raw, {"image", "profile", "interpreter", "interpreters", "timeout_seconds", "memory_mb", "cpus", "pids", "storage_mb"}, label)
        image = raw.get("image")
        profile = raw.get("profile")
        if backend == "remote":
            if "image" in raw or not _name(profile):
                raise ValueError(f"{label} requires a named remote profile instead of an image.")
            image = ""
        elif "profile" in raw or not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ValueError(f"{label}.image must be a complete local image ID.")
        interpreter = raw.get("interpreter", "/usr/local/bin/python")
        raw_interpreters = raw.get("interpreters")
        if "interpreters" in raw and "interpreter" in raw:
            raise ValueError(f"{label} cannot combine interpreter and interpreters.")
        if "interpreters" in raw and (
            not isinstance(raw_interpreters, dict) or not 1 <= len(raw_interpreters) <= 16
        ):
            raise ValueError(f"{label}.interpreters must be a nonempty table of at most 16 languages.")
        interpreters = raw_interpreters if raw_interpreters is not None else {"python": interpreter}
        for language, executable in interpreters.items():
            if not _name(language) or not isinstance(executable, str) or not re.fullmatch(
                r"/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+", executable
            ) or any(part in {".", ".."} for part in executable.split("/")):
                raise ValueError(f"{label}.interpreter must be an absolute container executable path with a valid language name.")
        cpus = raw.get("cpus", 1.0)
        if type(cpus) not in (int, float) or not 0.1 <= cpus <= 8:
            raise ValueError(f"{label}.cpus must be in [0.1, 8].")
        runtimes.append(RuntimeConfig(
            name, image, interpreter,
            _int(raw.get("timeout_seconds", 60), 1, 600, label + ".timeout_seconds"),
            _int(raw.get("memory_mb", 512), 64, 8192, label + ".memory_mb"),
            float(cpus), _int(raw.get("pids", 64), 8, 512, label + ".pids"),
            _int(raw.get("storage_mb", 64), 16, 512, label + ".storage_mb"),
            tuple(interpreters.items()) if raw_interpreters is not None else (),
            profile=profile,
        ))
    mappings = values.get("skills", {})
    if not isinstance(mappings, dict) or len(mappings) > 100:
        raise ValueError("sandbox.skills must be a table of at most 100 skill mappings.")
    for skill, runtime in mappings.items():
        if not _name(skill) or not isinstance(runtime, str) or runtime not in raw_runtimes:
            raise ValueError("Invalid sandbox skill runtime mapping.")
    network_skills = values.get("network_enabled_skills", [])
    if (not isinstance(network_skills, list) or len(network_skills) > 100
            or any(not _name(skill) or skill not in mappings for skill in network_skills)
            or len(set(network_skills)) != len(network_skills)):
        raise ValueError("sandbox.network_enabled_skills must list unique explicitly mapped skill names.")
    interpreter = values.get("code_interpreter")
    if interpreter is not None and (not isinstance(interpreter, str) or interpreter not in raw_runtimes):
        raise ValueError("sandbox.code_interpreter must name an approved runtime.")
    if backend == "remote":
        executable, distribution, launcher = "", None, None
    else:
        executable, distribution, launcher = resolve_docker_settings(
            backend, values.get("docker_executable"),
            values.get("wsl_distribution"), values.get("wsl_executable"),
        )
    return SandboxConfig(
        enabled, tuple(runtimes), tuple(mappings.items()), interpreter,
        executable, backend, distribution, launcher, tuple(network_skills), remote,
    )
