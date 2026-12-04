from __future__ import annotations

import asyncio
import io
import json
import os
import tarfile
from pathlib import Path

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
[sandbox.runtimes.python]
image = "{IMAGE}"
[sandbox.skills]
pdf = "python"
''', encoding="utf-8")
    policy = load_admin_config(path).sandbox
    assert policy.enabled
    assert policy.skill_runtime("pdf").image == IMAGE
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
])
def test_config_rejects_unsafe_or_unknown_values(value):
    with pytest.raises(ValueError):
        parse_sandbox_config(value)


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
    def __init__(self, *, unsafe=None, exit_code=0, fail_stage=None):
        self.calls = []
        self.unsafe = unsafe
        self.exit_code = exit_code
        self.fail_stage = fail_stage
        self.tmpfs = {}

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
            assert "--network" in args and args[args.index("--network") + 1] == "none"
            assert "--read-only" in args and "--privileged" not in args and "--mount" not in args
            return CommandResult(0, b"container", b"")
        if args[0] == "inspect":
            host = {"NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False,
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
async def test_real_docker_when_operator_supplies_local_image():
    image = os.environ.get("CLI_AGENT_SANDBOX_TEST_IMAGE")
    if not image:
        pytest.skip("Explicit local Docker image ID required")
    runtime = RuntimeConfig("integration", image)
    code = b"""import os, pathlib, socket
assert os.getuid() == 65532
assert not pathlib.Path('/var/run/docker.sock').exists()
try:
    socket.create_connection(('192.0.2.1', 443), timeout=1)
except OSError:
    pass
else:
    raise AssertionError('external network available')
assert pathlib.Path('/work/input/data.bin').read_bytes() == b'\\x00\\xff'
pathlib.Path('/output/result.bin').write_bytes(b'\\x01\\xff')
print('sandbox-ok')
"""
    result = await SandboxRuntime().execute(runtime, [runtime.interpreter, "/work/main.py"],
        {"main.py": code, "input/data.bin": b"\x00\xff"})
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "sandbox-ok"
    assert result.files == {"result.bin": b"\x01\xff"}
