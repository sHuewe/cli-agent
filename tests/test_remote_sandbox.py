import json

import httpx
import pytest

from cli_agent.sandbox.executor import create_sandbox_executor
from cli_agent.sandbox.protocol import SCHEMA, decode_result, parse_wire, result_payload, wire_json
from cli_agent.sandbox.remote import RemoteSandboxExecutor
from cli_agent.sandbox.runtime import ExecutionResult, SandboxError
from cli_agent.settings.sandbox_config import parse_sandbox_config


def remote_policy(tmp_path):
    import certifi
    token = tmp_path / "token"
    token.write_text("a" * 64, encoding="ascii")
    return {
        "enabled": True, "backend": "remote", "code_interpreter": "python",
        "remote": {"url": "https://sandbox-executor:8443/v1/execute",
                   "ca_file": certifi.where(), "token_file": str(token)},
        "runtimes": {"python": {"profile": "python-offline"}},
    }


def test_remote_factory_and_policy(tmp_path):
    policy = parse_sandbox_config(remote_policy(tmp_path))
    assert isinstance(create_sandbox_executor(policy), RemoteSandboxExecutor)
    rt = policy.runtime("python")
    assert rt.image == "" and rt.profile == "python-offline"
    assert not rt.network_enabled
    assert policy.remote.token not in repr(policy)
    assert not policy.remote.trust.include_default_cas


@pytest.mark.parametrize("change", ["http", "query", "image", "missing-profile", "docker-option", "missing-token"])
def test_invalid_remote_policy(tmp_path, change):
    values = remote_policy(tmp_path)
    if change == "http":
        values["remote"]["url"] = "http://sandbox-executor/v1/execute"
    elif change == "query":
        values["remote"]["url"] += "?x=1"
    elif change == "image":
        values["runtimes"]["python"]["image"] = "sha256:" + "a" * 64
    elif change == "missing-profile":
        del values["runtimes"]["python"]["profile"]
    elif change == "docker-option":
        values["docker_executable"] = "/usr/bin/docker"
    else:
        del values["remote"]["token_file"]
    with pytest.raises(ValueError):
        parse_sandbox_config(values)


class ResponseStream(httpx.AsyncByteStream):
    def __init__(self, payload):
        self.payload = payload

    async def __aiter__(self):
        yield self.payload


@pytest.mark.asyncio
async def test_remote_execution_contract(tmp_path):
    policy = parse_sandbox_config(remote_policy(tmp_path))
    def handle(request):
        assert str(request.url) == policy.remote.url
        assert request.headers["authorization"] == "Bearer " + policy.remote.token
        data = json.loads(request.content)
        assert data["schema"] == SCHEMA and data["profile"] == "python-offline"
        assert data["files"] == {"main.py": "eA=="}
        assert data["network_enabled"] is False
        return httpx.Response(200, headers={"content-type": "application/json"},
            stream=ResponseStream(wire_json({"schema": SCHEMA, "exit_code": 0,
                "stdout": "ok", "stderr": "", "files": {"result.bin": "AP8="}})))
    executor = RemoteSandboxExecutor(policy.remote, transport=httpx.MockTransport(handle))
    result = await executor.execute(policy.runtime("python"),
        ["/usr/local/bin/python", "/work/main.py"], {"main.py": b"x"})
    assert result.files == {"result.bin": b"\x00\xff"} and result.stdout == "ok"


@pytest.mark.asyncio
async def test_remote_does_not_follow_redirect(tmp_path):
    policy = parse_sandbox_config(remote_policy(tmp_path))
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(307, headers={"location": "https://evil.example/v1/execute"})
    executor = RemoteSandboxExecutor(policy.remote, transport=httpx.MockTransport(handle))
    with pytest.raises(SandboxError):
        await executor.execute(policy.runtime("python"), ["/usr/local/bin/python"], {})
    assert len(requests) == 1


@pytest.mark.parametrize("files", [{"../escape": "eA=="}, {"a": "!"}, {"a": "eA==", "a/b": "eA=="}])
def test_untrusted_remote_files(files):
    with pytest.raises(SandboxError):
        decode_result({"schema": SCHEMA, "exit_code": 0, "stdout": "", "stderr": "", "files": files})


def test_reject_duplicate_keys_and_failed_outputs():
    with pytest.raises(SandboxError):
        parse_wire(b'{"schema":"one","schema":"two"}')
    with pytest.raises(SandboxError):
        decode_result({"schema": SCHEMA, "exit_code": 1, "stdout": "", "stderr": "", "files": {"x": "eA=="}})


@pytest.mark.parametrize("field", ["stdout", "stderr"])
@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"])
@pytest.mark.asyncio
async def test_remote_rejects_lone_surrogate_logs(tmp_path, field, surrogate):
    policy = parse_sandbox_config(remote_policy(tmp_path))
    payload = {"schema": SCHEMA, "exit_code": 0, "stdout": "", "stderr": "", "files": {}}
    payload[field] = surrogate

    def handle(_request):
        return httpx.Response(200, headers={"content-type": "application/json"},
                              stream=ResponseStream(wire_json(payload)))

    executor = RemoteSandboxExecutor(policy.remote, transport=httpx.MockTransport(handle))
    with pytest.raises(SandboxError, match="Invalid sandbox execution result"):
        await executor.execute(policy.runtime("python"), ["/usr/local/bin/python"], {})
    with pytest.raises(SandboxError, match="Invalid sandbox execution result"):
        result_payload(ExecutionResult(0, payload["stdout"], payload["stderr"], {}))


def test_valid_unicode_logs_round_trip():
    result = ExecutionResult(0, "Grüße 🌍", "日本語", {})
    decoded = decode_result(parse_wire(wire_json(result_payload(result))))
    assert decoded == result
    json.dumps(decoded.stdout, ensure_ascii=False).encode("utf-8")


def test_remote_file_mapping_checks_quotas_without_opening_tar(monkeypatch):
    from cli_agent.sandbox import protocol, runtime

    def unexpected_tar(*args, **kwargs):
        pytest.fail("JSON mapping validation must not construct a TAR archive")

    monkeypatch.setattr(runtime.tarfile, "open", unexpected_tar)
    monkeypatch.setattr(runtime, "MAX_FILES", 4)
    files = {"a/b/first": b"one", "a/b/second": b"two"}
    assert protocol.decode_files(protocol.encode_files(files)) == files

    with pytest.raises(SandboxError, match="entry quota"):
        protocol.encode_files({"a/b/c/d/file": b""})
    with pytest.raises(SandboxError, match="entry quota"):
        protocol.decode_files({"a/b/c/d/file": ""})
    with pytest.raises(SandboxError, match="Conflicting"):
        protocol.encode_files({"a": b"", "a/b": b""})
    with pytest.raises(SandboxError, match="Conflicting"):
        protocol.decode_files({"a": "", "a/b": ""})
