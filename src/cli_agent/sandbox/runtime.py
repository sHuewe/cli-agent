"""Generic container execution with explicit network policy; accepts only bytes, never host paths."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import tarfile
import uuid
from dataclasses import dataclass
from typing import Mapping, Sequence
from pathlib import PurePosixPath, PureWindowsPath

from cli_agent.settings.sandbox_config import RuntimeConfig, resolve_docker_settings, _host_platform

logger = logging.getLogger(__name__)
MAX_FILE_BYTES = 20_000_000
MAX_TRANSFER_BYTES = 32_000_000
MAX_FILES = 512  # Includes implicit parent directories.
MAX_PATH_DEPTH = 32
MAX_LOG_BYTES = 64_000
MAX_ARCHIVE_BYTES = 36_000_000
USER = "65532:65532"
_SAFE_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,127}\Z")


class SandboxError(RuntimeError):
    """Sanitized execution or policy failure."""


@dataclass(frozen=True)
class ExecutionResult:
    exit_code: int
    stdout: str
    stderr: str
    files: dict[str, bytes]


def safe_relative_path(name: str) -> str:
    if not isinstance(name, str) or not name or len(name) > 512:
        raise SandboxError("Invalid sandbox file path.")
    parts = name.split("/")
    if len(parts) > MAX_PATH_DEPTH or any(
        not _SAFE_PART.fullmatch(p) or p.endswith((".", " ")) for p in parts
    ):
        raise SandboxError("Invalid sandbox file path.")
    return name


def validate_file_mapping(files: Mapping[str, bytes]) -> set[str]:
    """Bound logical entries and bytes without materializing a TAR.

    Return the unique implicit parent directories for the local archive writer.
    Both local and remote executors use the same path and payload limits.
    """
    if len(files) > MAX_FILES:
        raise SandboxError("Sandbox file entry quota exceeded.")
    directories: set[str] = set()
    total = 0
    for name, payload in files.items():
        safe_relative_path(name)
        if not isinstance(payload, bytes) or len(payload) > MAX_FILE_BYTES:
            raise SandboxError("Invalid sandbox input.")
        total += len(payload)
        if total > MAX_TRANSFER_BYTES:
            raise SandboxError("Sandbox transfer quota exceeded.")
        parts = name.split("/")
        for i in range(1, len(parts)):
            directory = "/".join(parts[:i])
            if directory in files:
                raise SandboxError("Conflicting sandbox input paths.")
            directories.add(directory)
            if len(directories) + len(files) > MAX_FILES:
                raise SandboxError("Sandbox file entry quota exceeded.")
    return directories


class _BoundedArchiveBuffer(io.BytesIO):
    def write(self, data: bytes) -> int:
        # Count actual GNU headers, long-name records, data and final padding
        # before allocating them, not only the file payload sizes.
        if self.tell() + len(data) > MAX_ARCHIVE_BYTES:
            raise SandboxError("Sandbox input archive exceeds quota.")
        return super().write(data)


def pack_inputs(files: Mapping[str, bytes]) -> bytes:
    directories = validate_file_mapping(files)
    # USTAR cannot encode all paths accepted by safe_relative_path (in
    # particular a basename over 100 bytes). GNU long-name records support
    # those paths and are understood by common Linux tar implementations.
    with _BoundedArchiveBuffer() as buffer:
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as archive:
            for directory in sorted(directories):
                info = tarfile.TarInfo(directory)
                info.type = tarfile.DIRTYPE
                info.mode = 0o700
                info.uid = info.gid = 65532
                archive.addfile(info)
            for name, payload in sorted(files.items()):
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                info.mode = 0o600
                info.uid = info.gid = 65532
                archive.addfile(info, io.BytesIO(payload))
        return buffer.getvalue()


def unpack_outputs(raw: bytes) -> dict[str, bytes]:
    """Never extract untrusted TARs on the host. Return only bounded regular bytes."""
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise SandboxError("Sandbox output archive exceeds quota.")
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for member in archive:
                name = member.name
                if name in {".", "./"} and member.isdir():
                    continue
                if name.startswith("./"):
                    name = name[2:]
                name = safe_relative_path(name)
                if name in seen or len(seen) >= MAX_FILES:
                    raise SandboxError("Duplicate or excessive sandbox output entries.")
                seen.add(name)
                if member.isdir():
                    continue
                if member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE} or member.sparse:
                    raise SandboxError("Sandbox output must contain only regular files and directories.")
                total += member.size
                if member.size < 0 or member.size > MAX_FILE_BYTES or total > MAX_TRANSFER_BYTES:
                    raise SandboxError("Sandbox output quota exceeded.")
                stream = archive.extractfile(member)
                if stream is None:
                    raise SandboxError("Invalid sandbox output.")
                data = stream.read(member.size + 1)
                if len(data) != member.size:
                    raise SandboxError("Incomplete sandbox output.")
                files[name] = data
    except (tarfile.TarError, OSError, ValueError, OverflowError) as exc:
        raise SandboxError("Invalid sandbox output archive.") from exc
    directories = validate_file_mapping(files)
    if len(seen | directories) > MAX_FILES:
        raise SandboxError("Sandbox output entry quota exceeded.")
    return files


@dataclass(frozen=True)
class CommandResult:
    code: int
    stdout: bytes
    stderr: bytes


class DockerBackend:
    """Fixed local daemon, bounded CLI I/O, no shell or model-selected Docker flags."""

    def __init__(self, executable: str | None = None, *, backend: str = "docker",
                 wsl_distribution: str | None = None, wsl_executable: str | None = None):
        try:
            docker, distribution, launcher = resolve_docker_settings(
                backend, executable, wsl_distribution, wsl_executable,
            )
        except ValueError as exc:
            raise SandboxError(str(exc)) from exc
        self.executable = docker
        if backend == "docker-wsl":
            # Never invoke a shell or rely on WSL's default distro, cwd,
            # PATH, Docker context or inherited Linux environment.
            self.command_prefix = (
                launcher, "--distribution", distribution, "--cd", "/", "--exec",
                "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "HOME=/nonexistent",
                docker, "--host", "unix:///var/run/docker.sock",
            )
            self.cwd = str(PureWindowsPath(launcher).parent)
        else:
            windows = _host_platform() == "win32"
            endpoint = "npipe:////./pipe/docker_engine" if windows else "unix:///var/run/docker.sock"
            self.command_prefix = (docker, "--host", endpoint)
            self.cwd = str((PureWindowsPath if windows else PurePosixPath)(docker).parent)

    async def command(self, *args: str, data: bytes = b"", limit: int = MAX_LOG_BYTES) -> CommandResult:
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith(("DOCKER_", "WSLENV", "WSL_"))}
        process = await asyncio.create_subprocess_exec(
            *self.command_prefix, *args, env=env, cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def read(stream, maximum):
            chunks = bytearray()
            while chunk := await stream.read(65536):
                chunks.extend(chunk)
                if len(chunks) > maximum:
                    raise SandboxError("Sandbox command output exceeds quota.")
            return bytes(chunks)

        async def write():
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

        tasks = [asyncio.create_task(read(process.stdout, limit)),
                 asyncio.create_task(read(process.stderr, MAX_LOG_BYTES)),
                 asyncio.create_task(write())]
        try:
            stdout, stderr, _ = await asyncio.gather(*tasks)
            return CommandResult(await process.wait(), stdout, stderr)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # Drain bounded pipe buffers after killing the CLI; otherwise wait()
            # can hang when a pipe was paused at its high-water mark.
            async def discard(stream):
                while await stream.read(65536):
                    pass
            await asyncio.gather(discard(process.stdout), discard(process.stderr))
            await process.wait()


class SandboxRuntime:
    """Language-independent execution contract. Only trusted host callers choose argv."""

    def __init__(self, backend: DockerBackend | None = None):
        self.backend = backend or DockerBackend()

    async def _checked(self, *args, **kwargs) -> bytes:
        result = await self.backend.command(*args, **kwargs)
        if result.code:
            raise SandboxError("Docker sandbox operation failed.")
        return result.stdout

    @staticmethod
    def _inspect(raw: bytes) -> dict:
        try:
            items = json.loads(raw)
            if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
                raise ValueError
            return items[0]
        except (ValueError, UnicodeError) as exc:
            raise SandboxError("Invalid Docker inspection result.") from exc

    @staticmethod
    def _verify(container: dict, image: dict, runtime: RuntimeConfig, tmpfs: dict) -> None:
        host = container.get("HostConfig") or {}
        network_mode = "bridge" if runtime.network_enabled else "none"
        networks = (container.get("NetworkSettings") or {}).get("Networks") or {}
        config = container.get("Config") or {}
        image_config = image.get("Config") or {}
        expected_env = dict(e.split("=", 1) for e in image_config.get("Env") or [])
        # Container-local private tmpfs; no host temporary directory.
        expected_env.update(HOME="/tmp")  # nosec B108
        actual_env = config.get("Env") or []
        if (
            container.get("Image") != runtime.image
            or config.get("User") != USER
            or config.get("Entrypoint") != ["/bin/sleep"]
            or config.get("Cmd") != ["86400"]
            or config.get("WorkingDir") != "/work"
            or config.get("Volumes")
            or (config.get("Healthcheck") or {}).get("Test", ["NONE"]) != ["NONE"]
            or len(actual_env) != len(expected_env)
            or dict(e.split("=", 1) for e in actual_env) != expected_env
            or host.get("NetworkMode") != network_mode
            or set(networks) - {network_mode}
            or host.get("ReadonlyRootfs") is not True
            or host.get("Privileged") is not False
            or set(host.get("CapDrop") or []) != {"ALL"}
            or host.get("CapAdd")
            or not any(x in {"no-new-privileges", "no-new-privileges:true"}
                       for x in host.get("SecurityOpt") or [])
            or any(x.startswith(("seccomp=unconfined", "apparmor=unconfined", "label=disable"))
                   for x in host.get("SecurityOpt") or [])
            or host.get("Binds") or host.get("Devices") or host.get("DeviceRequests")
            or host.get("DeviceCgroupRules") or host.get("VolumesFrom")
            or host.get("Mounts") or host.get("PortBindings") or host.get("PublishAllPorts")
            or host.get("PidMode") not in {"", "private", None}
            or host.get("IpcMode") != "private"
            or (host.get("LogConfig") or {}).get("Type") != "none"
            or host.get("UTSMode") == "host" or host.get("UsernsMode") == "host"
            or host.get("Memory") != runtime.memory_mb * 1024**2
            or host.get("MemorySwap") != runtime.memory_mb * 1024**2
            or host.get("NanoCpus") != int(runtime.cpus * 1_000_000_000)
            or host.get("PidsLimit") != runtime.pids
            or host.get("Tmpfs") != tmpfs
            or any(m.get("Type") != "tmpfs" or m.get("Destination") not in tmpfs
                   for m in container.get("Mounts") or [])
        ):
            raise SandboxError("Docker container does not satisfy the sandbox policy.")

    async def execute(self, runtime: RuntimeConfig, argv: Sequence[str],
                      files: Mapping[str, bytes]) -> ExecutionResult:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", runtime.image):
            raise SandboxError("A complete local image ID is required.")
        if not argv or not isinstance(argv[0], str) or not argv[0].startswith("/") or any(
            not isinstance(arg, str) or "\x00" in arg or len(arg) > 65536 for arg in argv
        ) or len(argv) > 128:
            raise SandboxError("Invalid sandbox command.")
        if type(runtime.network_enabled) is not bool:
            raise SandboxError("Invalid sandbox network policy.")
        network_mode = "bridge" if runtime.network_enabled else "none"
        archive = pack_inputs(files)
        name = "cli-agent-sandbox-" + uuid.uuid4().hex
        created = False
        tmpfs = {path: f"rw,nosuid,nodev,noexec,size={runtime.storage_mb}m,uid=65532,gid=65532,mode=0700"
                 # Private container tmpfs mounts, uid/gid 65532, mode 0700.
                 for path in ("/work", "/output", "/tmp")}  # nosec B108
        async def run():
            nonlocal created
            image = self._inspect(await self._checked("image", "inspect", runtime.image, limit=1_000_000))
            if image.get("Id") != runtime.image or (image.get("Config") or {}).get("Volumes"):
                raise SandboxError("Runtime image must be local, pinned and free of volumes.")
            if image.get("Os") != "linux":
                raise SandboxError("Only Linux container images are supported.")
            flags = [
                "create", "--name", name, "--pull", "never", "--network", network_mode,
                "--read-only", "--user", USER, "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true", "--ipc", "private",
                "--memory", f"{runtime.memory_mb}m", "--memory-swap", f"{runtime.memory_mb}m",
                "--cpus", str(runtime.cpus), "--pids-limit", str(runtime.pids),
                "--log-driver", "none", "--no-healthcheck",
                "--workdir", "/work", "--env", "HOME=/tmp", "--entrypoint", "/bin/sleep",
            ]
            for path, opts in tmpfs.items():
                flags.extend(("--tmpfs", path + ":" + opts))
            created = True  # A timed-out create may still have created the named container.
            await self._checked(*flags, runtime.image, "86400")
            self._verify(self._inspect(await self._checked("inspect", name, limit=1_000_000)),
                         image, runtime, tmpfs)
            await self._checked("start", name)
            await self._checked("exec", "-i", name, "/bin/tar", "-C", "/work", "-xf", "-", data=archive)
            result = await self.backend.command("exec", name, *argv)
            output = {}
            if result.code == 0:
                raw = await self._checked("exec", name, "tar", "-C", "/output", "-cf", "-", ".", limit=MAX_ARCHIVE_BYTES)
                output = unpack_outputs(raw)
            return ExecutionResult(result.code, result.stdout.decode("utf-8", "replace"),
                                   result.stderr.decode("utf-8", "replace"), output)
        try:
            return await asyncio.wait_for(run(), timeout=runtime.timeout_seconds)
        except (TimeoutError, OSError) as exc:
            raise SandboxError("Sandbox execution timed out or Docker is unavailable.") from exc
        finally:
            if created:
                try:
                    result = await asyncio.wait_for(self.backend.command("rm", "-f", "-v", name), timeout=15)
                    if result.code:
                        logger.warning("sandbox_cleanup_failed container=%s", name)
                        raise SandboxError("Sandbox container cleanup failed.")
                except (TimeoutError, OSError) as exc:
                    logger.warning("sandbox_cleanup_failed container=%s", name)
                    raise SandboxError("Sandbox container cleanup failed.") from exc
