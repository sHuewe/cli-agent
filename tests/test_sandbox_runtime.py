from __future__ import annotations

import asyncio
import io
import json
import os
import tarfile
from pathlib import Path
from dataclasses import replace

import pytest

from cli_agent.sandbox.runtime import (
    CommandResult, DockerBackend, SandboxError, SandboxRuntime, pack_inputs,
    safe_relative_path, unpack_outputs,
)
from cli_agent.settings.sandbox_config import RuntimeConfig, SandboxConfig, parse_sandbox_config

IMAGE = "sha256:" + "a" * 64


def config():
    return RuntimeConfig("python", IMAGE)


def test_config_admin_only_and_explicit_mapping(tmp_path):
    from cli_agent.settings.admin_config import load_admin_config
    path = tmp_path / "admin.toml"
    path.write_text(f'''
[sandbox]
enabled = true
code_interpreter = "python"
network_enabled_skills = ["pdf"]
[sandbox.runtimes.python]
image = "{IMAGE}"
[sandbox.skills]
pdf = "python"
''', encoding="utf-8")
    policy = load_admin_config(path).sandbox
    assert policy.enabled
    assert policy.skill_runtime("pdf").image == IMAGE
    assert policy.skill_runtime("pdf").network_enabled is True
    assert policy.runtime("python").network_enabled is False
    assert policy.skill_runtime("other") is None
    assert policy.code_interpreter == "python"
    assert not SandboxConfig().enabled
    assert not load_admin_config(tmp_path / "missing.toml").sandbox.enabled


@pytest.mark.parametrize("value", [
    {"enabled": "true"}, {"network": True},
    {"runtimes": {"python": {"image": "python:3.13"}}},
    {"runtimes": {"python": {"image": IMAGE, "privileged": True}}},
    {"runtimes": {"python": {"image": IMAGE, "interpreter": "../python"}}},
    {"runtimes": {"python": {"image": IMAGE, "memory_mb": 0}}},
    {"runtimes": {"python": {"image": IMAGE, "timeout_seconds": True}}},
    {"runtimes": {"python": {"image": IMAGE, "cpus": float("nan")}}},
    {"skills": {"pdf": "missing"}}, {"code_interpreter": "missing"},
    {"docker_executable": "docker"},
    {"network_enabled_skills": True},
    {"network_enabled_skills": ["unknown"]},
    {"network_enabled_skills": [{}]},
    {"runtimes": {"python": {"image": IMAGE, "network_enabled": True}}},
])
def test_config_rejects_unsafe_or_unknown_values(value):
    with pytest.raises(ValueError):
        parse_sandbox_config(value)


def test_network_grant_is_per_skill_and_requires_mapping():
    settings = {
        "enabled": True,
        "runtimes": {"python": {"image": IMAGE}},
        "skills": {"pdf": "python", "docx": "python"},
        "code_interpreter": "python",
    }
    default = parse_sandbox_config(settings)
    assert not default.skill_runtime("pdf").network_enabled
    policy = parse_sandbox_config({**settings, "network_enabled_skills": ["pdf"]})
    assert policy.skill_runtime("pdf").network_enabled
    assert not policy.skill_runtime("docx").network_enabled
    assert not policy.runtime("python").network_enabled
    assert policy.skill_runtime("missing") is None
    assert replace(policy, enabled=False).skill_runtime("pdf") is None
    for invalid in (["pdf", "pdf"], ["*"], ["PDF"], ["missing"], "pdf"):
        with pytest.raises(ValueError):
            parse_sandbox_config({**settings, "network_enabled_skills": invalid})


def test_backend_default_and_native_linux(monkeypatch):
    from cli_agent.settings import sandbox_config
    from cli_agent.sandbox import runtime
    monkeypatch.setattr(sandbox_config, "_host_platform", lambda: "linux")
    monkeypatch.setattr(runtime, "_host_platform", lambda: "linux")
    policy = parse_sandbox_config({})
    assert policy.backend == "docker"
    assert policy.docker_executable == "/usr/bin/docker"
    assert DockerBackend().command_prefix == (
        "/usr/bin/docker", "--host", "unix:///var/run/docker.sock",
    )


def test_native_windows_docker_desktop(monkeypatch):
    from cli_agent.settings import sandbox_config
    from cli_agent.sandbox import runtime
    monkeypatch.setattr(sandbox_config, "_host_platform", lambda: "win32")
    monkeypatch.setattr(runtime, "_host_platform", lambda: "win32")
    policy = parse_sandbox_config({"backend": "docker"})
    backend = DockerBackend(policy.docker_executable)
    assert backend.command_prefix == (
        r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",
        "--host", "npipe:////./pipe/docker_engine",
    )


def test_wsl_transport_is_explicit_and_propagated(monkeypatch):
    from cli_agent.settings import sandbox_config
    from cli_agent.runtime.sandbox_tools import SandboxTools
    monkeypatch.setattr(sandbox_config, "_host_platform", lambda: "win32")
    policy = parse_sandbox_config({
        "enabled": True, "backend": "docker-wsl", "wsl_distribution": "Ubuntu 24.04",
    })
    backend = SandboxTools(policy).runtime.backend
    assert policy.docker_executable == "/usr/bin/docker"
    assert backend.command_prefix == (
        r"C:\Windows\System32\wsl.exe", "--distribution", "Ubuntu 24.04",
        "--cd", "/", "--exec", "/usr/bin/env", "-i", "PATH=/usr/bin:/bin",
        "HOME=/nonexistent", "/usr/bin/docker", "--host", "unix:///var/run/docker.sock",
    )
    assert backend.cwd == r"C:\Windows\System32"
    custom = parse_sandbox_config({
        "backend": "docker-wsl", "wsl_distribution": "Ubuntu",
        "docker_executable": "/opt/docker/bin/docker",
        "wsl_executable": r"D:\Windows\System32\wsl.exe",
    })
    prefix = SandboxTools(custom).runtime.backend.command_prefix
    assert prefix[0] == r"D:\Windows\System32\wsl.exe"
    assert prefix[-3] == "/opt/docker/bin/docker"


@pytest.mark.parametrize("value", [
    {"backend": "auto"}, {"backend": "docker-wsl"},
    {"backend": "docker-wsl", "wsl_distribution": "--help"},
    {"backend": "docker-wsl", "wsl_distribution": "Ubuntu\n"},
    {"backend": "docker-wsl", "wsl_distribution": "Ubuntu", "docker_executable": "docker"},
    {"backend": "docker-wsl", "wsl_distribution": "Ubuntu", "docker_executable": r"C:\docker.exe"},
    {"backend": "docker-wsl", "wsl_distribution": "Ubuntu", "wsl_executable": "wsl.exe"},
    {"backend": "docker-wsl", "wsl_distribution": "Ubuntu", "wsl_executable": r"\\server\share\wsl.exe"},
    {"backend": "docker", "wsl_distribution": "Ubuntu"},
    {"backend": "docker", "wsl_executable": r"C:\Windows\System32\wsl.exe"},
])
def test_wsl_rejects_ambiguous_or_untrusted_transport(monkeypatch, value):
    from cli_agent.settings import sandbox_config
    monkeypatch.setattr(sandbox_config, "_host_platform", lambda: "win32")
    with pytest.raises(ValueError):
        parse_sandbox_config(value)


def test_wsl_not_supported_on_linux(monkeypatch):
    from cli_agent.settings import sandbox_config
    monkeypatch.setattr(sandbox_config, "_host_platform", lambda: "linux")
    with pytest.raises(ValueError, match="Windows"):
        parse_sandbox_config({"backend": "docker-wsl", "wsl_distribution": "Ubuntu"})


@pytest.mark.asyncio
async def test_wsl_command_preserves_binary_streams_and_does_not_inherit_docker_context(monkeypatch):
    from cli_agent.settings import sandbox_config
    monkeypatch.setattr(sandbox_config, "_host_platform", lambda: "win32")
    monkeypatch.setenv("DOCKER_HOST", "tcp://untrusted:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "untrusted")
    monkeypatch.setenv("WSLENV", "DOCKER_HOST/u")
    received = {}

    class Stdin:
        def write(self, data):
            received["data"] = data

        async def drain(self):
            pass

        def close(self):
            pass

    class Process:
        def __init__(self):
            self.stdin = Stdin()
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_data(b"\x00\xff")
            self.stdout.feed_eof()
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()
            self.returncode = 0

        async def wait(self):
            return 0

    async def spawn(*argv, **kwargs):
        received["argv"] = argv
        received["kwargs"] = kwargs
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    backend = DockerBackend(backend="docker-wsl", wsl_distribution="Ubuntu")
    args = ("exec", "-i", "container", "/bin/tar", "-C", "/work", "-xf", "-")
    result = await backend.command(*args, data=b"\x00\xff")
    assert result.stdout == b"\x00\xff"
    assert received["data"] == b"\x00\xff"
    assert received["argv"] == (*backend.command_prefix, *args)
    assert received["kwargs"]["stdin"] == asyncio.subprocess.PIPE
    assert received["kwargs"]["stdout"] == asyncio.subprocess.PIPE
    assert received["kwargs"]["cwd"] == r"C:\Windows\System32"
    assert all(not key.upper().startswith(("DOCKER_", "WSLENV", "WSL_"))
               for key in received["kwargs"]["env"])


@pytest.mark.parametrize("path", ["../x", "/x", "C:/x", "a\\b", "a//b", "a/../b", ".env", "a.", "a\nb"])
def test_relative_paths(path):
    with pytest.raises(SandboxError):
        safe_relative_path(path)


def test_pack_and_unpack_binary_files():
    raw = pack_inputs({"input/data.bin": b"\x00\xff", "script.py": b"print(1)"})
    assert unpack_outputs(raw) == {"input/data.bin": b"\x00\xff", "script.py": b"print(1)"}
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        assert all(m.uid == m.gid == 65532 for m in archive)
    with pytest.raises(SandboxError):
        pack_inputs({"a": b"x", "a/b": b"y"})


@pytest.mark.parametrize("name", [
    "input/" + "a" * 101 + ".txt",
    "skill/" + "b" * 128 + "/asset.bin",
    "/".join(("c" * 128, "d" * 128, "e" * 128, "f" * 125)),
])
def test_pack_supports_all_accepted_path_lengths(name):
    assert safe_relative_path(name) == name
    raw = pack_inputs({name: b"\x00\xff"})
    assert unpack_outputs(raw) == {name: b"\x00\xff"}
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        item = archive.getmember(name)
        assert item.uid == item.gid == 65532
        assert item.mode == 0o600
        assert archive.extractfile(item).read() == b"\x00\xff"
        assert all(m.mode == 0o700 and m.uid == m.gid == 65532
                   for m in archive if m.isdir())


@pytest.mark.parametrize("name,kind", [
    ("../escape", tarfile.REGTYPE), ("/absolute", tarfile.REGTYPE),
    ("link", tarfile.SYMTYPE), ("link", tarfile.LNKTYPE), ("pipe", tarfile.FIFOTYPE),
])
def test_no_host_extraction_or_special_files(name, kind):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        item = tarfile.TarInfo(name)
        item.type = kind
        item.linkname = "/etc/passwd"
        archive.addfile(item)
    with pytest.raises(SandboxError):
        unpack_outputs(buffer.getvalue())


def test_duplicate_archive_entries_rejected():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.addfile(tarfile.TarInfo("x"))
        archive.addfile(tarfile.TarInfo("x"))
    with pytest.raises(SandboxError):
        unpack_outputs(buffer.getvalue())


class FakeBackend:
    def __init__(self, *, unsafe=None, exit_code=0, fail_stage=None, network_mode="none"):
        self.calls = []
        self.unsafe = unsafe
        self.exit_code = exit_code
        self.fail_stage = fail_stage
        self.tmpfs = {}
        self.network_mode = network_mode

    async def command(self, *args, data=b"", limit=64000):
        self.calls.append((args, data))
        if args[0] == self.fail_stage:
            return CommandResult(1, b"", b"failure")
        if args[:2] == ("image", "inspect"):
            return CommandResult(0, json.dumps([{"Id": IMAGE, "Os": "linux",
                "Config": {"Env": ["PATH=/bin:/usr/bin"]}}]).encode(), b"")
        if args[0] == "create":
            for i, flag in enumerate(args):
                if flag == "--tmpfs":
                    path, options = args[i + 1].split(":", 1)
                    self.tmpfs[path] = options
            assert "--pull" in args and args[args.index("--pull") + 1] == "never"
            assert "--network" in args and args[args.index("--network") + 1] == self.network_mode
            assert "--read-only" in args and "--privileged" not in args and "--mount" not in args
            return CommandResult(0, b"container", b"")
        if args[0] == "inspect":
            host = {"NetworkMode": self.network_mode, "ReadonlyRootfs": True, "Privileged": False,
                    "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"],
                    "IpcMode": "private", "LogConfig": {"Type": "none"},
                    "Memory": 512 * 1024**2, "MemorySwap": 512 * 1024**2,
                    "NanoCpus": 1_000_000_000, "PidsLimit": 64, "Tmpfs": self.tmpfs}
            if self.unsafe:
                host.update(self.unsafe)
            payload = {"Image": IMAGE, "HostConfig": host, "Mounts": [],
                       "Config": {"User": "65532:65532", "Entrypoint": ["/bin/sleep"],
                                  "Cmd": ["86400"], "WorkingDir": "/work",
                                  "Env": ["PATH=/bin:/usr/bin", "HOME=/tmp"]}}
            return CommandResult(0, json.dumps([payload]).encode(), b"")
        if args[0] == "exec" and "/output" in args:
            assert args[-3:] == ("-cf", "-", ".")
            return CommandResult(0, pack_inputs({"result.bin": b"\x00\xff"}), b"")
        if args[0] == "exec" and "/usr/local/bin/python" in args:
            return CommandResult(self.exit_code, b"hello", b"stderr")
        return CommandResult(0, b"", b"")


@pytest.mark.asyncio
async def test_runtime_lifecycle_and_binary_transfer():
    backend = FakeBackend()
    result = await SandboxRuntime(backend).execute(config(), ["/usr/local/bin/python", "/work/main.py"],
                                                   {"main.py": b"print(1)"})
    assert result.exit_code == 0
    assert result.stdout == "hello" and result.stderr == "stderr"
    assert result.files == {"result.bin": b"\x00\xff"}
    assert [call[0][0] for call in backend.calls] == [
        "image", "create", "inspect", "start", "exec", "exec", "exec", "rm",
    ]
    assert unpack_outputs(backend.calls[4][1]) == {"main.py": b"print(1)"}


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe", [
    {"NetworkMode": "bridge"}, {"ReadonlyRootfs": False}, {"Privileged": True},
    {"Binds": ["/:/host"]}, {"CapAdd": ["SYS_ADMIN"]},
    {"SecurityOpt": []}, {"PidsLimit": 0}, {"Memory": 0},
    {"PidMode": "host"}, {"IpcMode": "host"}, {"DeviceRequests": [{}]},
])
async def test_runtime_rejects_policy_drift_before_start(unsafe):
    backend = FakeBackend(unsafe=unsafe)
    with pytest.raises(SandboxError, match="policy"):
        await SandboxRuntime(backend).execute(config(), ["/usr/local/bin/python"], {})
    assert "start" not in [call[0][0] for call in backend.calls]
    assert backend.calls[-1][0][0] == "rm"


@pytest.mark.asyncio
async def test_network_enabled_runtime_uses_bridge():
    backend = FakeBackend(network_mode="bridge")
    runtime = replace(config(), network_enabled=True)
    result = await SandboxRuntime(backend).execute(runtime, [runtime.interpreter], {})
    assert result.exit_code == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe", [
    {"NetworkMode": "none"}, {"NetworkMode": "host"},
    {"NetworkMode": "container:other"}, {"Privileged": True},
    {"PortBindings": {"80/tcp": [{"HostPort": "8080"}]}},
])
async def test_network_enabled_runtime_still_rejects_policy_drift(unsafe):
    backend = FakeBackend(network_mode="bridge", unsafe=unsafe)
    with pytest.raises(SandboxError, match="policy"):
        await SandboxRuntime(backend).execute(replace(config(), network_enabled=True),
                                              ["/usr/local/bin/python"], {})
    assert "start" not in [call[0][0] for call in backend.calls]
    assert backend.calls[-1][0][0] == "rm"


@pytest.mark.asyncio
async def test_failed_script_does_not_export_partial_files():
    backend = FakeBackend(exit_code=3)
    result = await SandboxRuntime(backend).execute(config(), ["/usr/local/bin/python"], {})
    assert result.exit_code == 3 and result.files == {}
    assert backend.calls[-1][0][0] == "rm"


@pytest.mark.asyncio
async def test_start_failure_still_cleans_container():
    backend = FakeBackend(fail_stage="start")
    with pytest.raises(SandboxError):
        await SandboxRuntime(backend).execute(config(), ["/usr/local/bin/python"], {})
    assert backend.calls[-1][0][0] == "rm"


@pytest.mark.asyncio
async def test_real_docker_when_operator_supplies_local_image(tmp_path, monkeypatch):
    image = os.environ.get("CLI_AGENT_SANDBOX_TEST_IMAGE")
    if not image:
        pytest.skip("Explicit local Docker image ID required")
    runtime = RuntimeConfig("integration", image)
    sentinel = tmp_path / "host-only.txt"
    sentinel.write_text("HOST-ONLY-SANDBOX-CONTRACT", encoding="utf-8")
    monkeypatch.setenv("CLI_AGENT_SANDBOX_HOST_SECRET", "HOST-ONLY-SANDBOX-CONTRACT")
    # Pass only the path, not its contents, to probe actual host isolation.
    code = (f"host_path = {str(sentinel)!r}\n".encode() + b"""import errno, os, pathlib, socket
assert not pathlib.Path(host_path).exists()
assert 'CLI_AGENT_SANDBOX_HOST_SECRET' not in os.environ
assert set(os.listdir('/sys/class/net')) == {'lo'}
assert os.statvfs('/').f_flag & os.ST_RDONLY
try:
    pathlib.Path('/sandbox-root-write-probe').write_text('must fail')
except OSError as exc:
    assert exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)
else:
    raise AssertionError('root filesystem unexpectedly writable')
assert os.getuid() == 65532
assert not pathlib.Path('/var/run/docker.sock').exists()
try:
    socket.create_connection(('192.0.2.1', 443), timeout=1)
except OSError:
    pass
else:
    raise AssertionError('external network available')
assert pathlib.Path('/work/input/data.bin').read_bytes() == b'\\x00\\xff'
assert (pathlib.Path('/work/input') / ('a' * 101 + '.txt')).read_bytes() == b'long-name'
assert (pathlib.Path('/work/skill') / ('b' * 128) / 'asset.bin').read_bytes() == b'long-directory'
pathlib.Path('/output/result.bin').write_bytes(b'\\x01\\xff')
print('sandbox-ok')
""")
    distro = os.environ.get("CLI_AGENT_SANDBOX_TEST_WSL_DISTRO")
    class ObservedDockerBackend(DockerBackend):
        created_name = None

        async def command(self, *args, **kwargs):
            result = await super().command(*args, **kwargs)
            if args[0] == "create" and result.code == 0:
                self.created_name = args[args.index("--name") + 1]
            return result

    backend = ObservedDockerBackend(
        os.environ.get("CLI_AGENT_SANDBOX_TEST_DOCKER_EXECUTABLE"),
        backend="docker-wsl" if distro else "docker",
        wsl_distribution=distro,
    )
    result = await SandboxRuntime(backend).execute(runtime, [runtime.interpreter, "/work/main.py"],
        {"main.py": code, "input/data.bin": b"\x00\xff",
         "input/" + "a" * 101 + ".txt": b"long-name",
         "skill/" + "b" * 128 + "/asset.bin": b"long-directory"})
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "sandbox-ok"
    assert result.files == {"result.bin": b"\x01\xff"}
    assert sentinel.read_text(encoding="utf-8") == "HOST-ONLY-SANDBOX-CONTRACT"
    assert backend.created_name
    after = await backend.command("ps", "-a", "--filter", f"name={backend.created_name}",
                                  "--format", "{{.Names}}")
    assert after.code == 0
    assert not after.stdout.strip()



def test_runtime_interpreters_preserve_legacy_default_and_allow_multiple_languages():
    policy = parse_sandbox_config({"runtimes": {
        "legacy": {"image": IMAGE, "interpreter": "/opt/python"},
        "office": {"image": IMAGE, "interpreters": {
            "python": "/usr/local/bin/python", "javascript": "/usr/bin/node", "bash": "/bin/bash",
        }},
        "node-only": {"image": IMAGE, "interpreters": {"javascript": "/usr/bin/node"}},
    }})
    assert policy.runtime("legacy").language_interpreters() == {"python": "/opt/python"}
    assert policy.runtime("office").language_interpreters()["bash"] == "/bin/bash"
    assert policy.runtime("node-only").language_interpreters() == {"javascript": "/usr/bin/node"}


@pytest.mark.parametrize("settings", [
    {"interpreters": {}}, {"interpreters": []},
    {"interpreters": {"javascript": "node"}},
    {"interpreters": {"javascript": "/usr/../node"}},
    {"interpreters": {"JavaScript": "/usr/bin/node"}},
    {"interpreters": {"python": "/usr/bin/python"}, "interpreter": "/usr/bin/python"},
])
def test_runtime_rejects_invalid_language_configuration(settings):
    with pytest.raises(ValueError):
        parse_sandbox_config({"runtimes": {"office": {"image": IMAGE, **settings}}})


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["create", "inspect", "exec"])
async def test_runtime_cleans_up_after_failed_docker_operation(stage):
    backend = FakeBackend(fail_stage=stage)
    with pytest.raises(SandboxError, match="operation failed"):
        await SandboxRuntime(backend).execute(config(), ["/usr/local/bin/python"], {})
    assert backend.calls[-1][0][:3] == ("rm", "-f", "-v")
    assert backend.calls[-1][0][-1] == next(
        args[args.index("--name") + 1] for args, _ in backend.calls if args[0] == "create"
    )


@pytest.mark.asyncio
async def test_failed_cleanup_is_not_reported_as_success():
    backend = FakeBackend(fail_stage="rm")
    with pytest.raises(SandboxError, match="cleanup failed"):
        await SandboxRuntime(backend).execute(config(), ["/usr/local/bin/python"], {})
    assert backend.calls[-1][0][0] == "rm"


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [[], ["python"], ["/bin/python", "bad\x00argument"]])
async def test_invalid_sandbox_command_never_reaches_docker(argv):
    backend = FakeBackend()
    with pytest.raises(SandboxError, match="Invalid sandbox command"):
        await SandboxRuntime(backend).execute(config(), argv, {})
    assert backend.calls == []


def test_sandbox_entry_budget_counts_unique_parent_directories(monkeypatch):
    from cli_agent.sandbox import runtime

    monkeypatch.setattr(runtime, "MAX_FILES", 4)
    # Two files plus two shared parents exactly consume the budget.
    files = {"a/b/first": b"", "a/b/second": b""}
    assert unpack_outputs(pack_inputs(files)) == files

    # Even empty files can exceed the entry budget through their parents.
    with pytest.raises(SandboxError, match="entry quota"):
        pack_inputs({"a/b/c/d/file": b""})


def test_sandbox_path_depth_is_bounded():
    from cli_agent.sandbox.runtime import MAX_PATH_DEPTH

    name = "/".join(["a"] * MAX_PATH_DEPTH)
    assert safe_relative_path(name) == name
    with pytest.raises(SandboxError, match="Invalid sandbox file path"):
        pack_inputs({name + "/file": b""})


@pytest.mark.asyncio
@pytest.mark.parametrize("quota", ["entries", "headers", "padding"])
async def test_invalid_archive_fails_before_docker_command(monkeypatch, quota):
    from cli_agent.sandbox import runtime

    # Long names force the GNU long-name record in addition to the file header.
    files = {"root/" + "a" * 128: b""}
    expected = len(pack_inputs(files))
    if quota == "entries":
        monkeypatch.setattr(runtime, "MAX_FILES", 1)
    elif quota == "headers":
        monkeypatch.setattr(runtime, "MAX_ARCHIVE_BYTES", 1024)
    else:
        monkeypatch.setattr(runtime, "MAX_ARCHIVE_BYTES", expected - 1)
    backend = FakeBackend()
    with pytest.raises(SandboxError, match="quota"):
        await SandboxRuntime(backend).execute(
            config(), ["/usr/local/bin/python"], files,
        )
    assert backend.calls == []
