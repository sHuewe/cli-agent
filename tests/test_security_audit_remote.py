import json
import threading

import httpx
import pytest

from cli_agent.security import audit_remote
from cli_agent.security.audit import SecurityAudit
from cli_agent.security.audit_remote import OtlpAuditSink, RemoteAuditConfig
from cli_agent.settings.admin_config import load_admin_config


ENDPOINT = "https://collector.example.org:4318/v1/logs"


def test_remote_policy_is_admin_only_and_disabled_by_default(tmp_path):
    path = tmp_path / "admin_config.toml"
    assert not load_admin_config(path).security_audit_remote.enabled
    path.write_text(
        '[security_audit]\nenabled = true\n'
        '[security_audit.remote]\nenabled = true\n'
        f'endpoint = "{ENDPOINT}"\ntimeout_seconds = 1\n',
        encoding="utf-8",
    )
    policy = load_admin_config(path)
    assert policy.security_audit_enabled
    assert policy.security_audit_remote.enabled
    assert policy.security_audit_remote.endpoint == ENDPOINT


@pytest.mark.parametrize("body", [
    'enabled = "true"',
    'enabled = true',
    'endpoint = "http://collector.example.org/v1/logs"',
    'endpoint = "https://user:password@collector.example.org/v1/logs"',
    'endpoint = "https://collector.example.org/v1/logs?token=secret"',
    'endpoint = "https://collector.example.org/v1/logs#fragment"',
    'endpoint = "https://collector.example.org:bad/v1/logs"',
    'endpoint = "https://collector.example.org"',
    'timeout_seconds = 0',
    'timeout_seconds = true',
    'timeout_seconds = inf',
    'ca_file = "relative.pem"',
    'token_env = "bad variable"',
    'protocol = "custom"',
    'headers = {Authorization = "secret"}',
])
def test_invalid_remote_policy(tmp_path, body):
    path = tmp_path / "admin_config.toml"
    path.write_text("[security_audit]\nenabled = true\n[security_audit.remote]\n" + body)
    with pytest.raises(ValueError):
        load_admin_config(path)


def test_remote_requires_audit_enabled(tmp_path):
    path = tmp_path / "admin_config.toml"
    path.write_text(f'[security_audit.remote]\nenabled = true\nendpoint = "{ENDPOINT}"\n')
    with pytest.raises(ValueError):
        load_admin_config(path)


def _sink(monkeypatch, handler):
    client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    monkeypatch.setattr(audit_remote, "_client", lambda config: client)
    return OtlpAuditSink(RemoteAuditConfig(enabled=True, endpoint=ENDPOINT))


def _response(request, status=200, body=b"{}"):
    # Streaming response matches the real HTTP transport's iter_raw behavior.
    return httpx.Response(status, stream=httpx.ByteStream(body), request=request)


def test_remote_exports_same_sanitized_record(monkeypatch, capsys):
    requests = []

    def handler(request):
        requests.append(request)
        return _response(request)

    sink = _sink(monkeypatch, handler)
    monkeypatch.setattr("cli_agent.security.audit.remote_audit_sink", lambda _: sink)
    try:
        audit = SecurityAudit("test-policy", RemoteAuditConfig(enabled=True, endpoint=ENDPOINT))
        audit.emit("tool_dispatch", "started", identifier="SYNTHETIC_SECRET")
        assert sink.close()
    finally:
        sink.close()
    local = json.loads(capsys.readouterr().err)
    assert len(requests) == 1
    assert str(requests[0].url) == ENDPOINT
    payload = json.loads(requests[0].content)
    log = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
    assert json.loads(log["body"]["stringValue"]) == local
    assert int(log["timeUnixNano"]) > 0
    assert b"SYNTHETIC_SECRET" not in requests[0].content
    assert sink.failed == sink.dropped == 0


@pytest.mark.parametrize("status,body", [
    (503, b"private server error"),
    (302, b"{}"),
    (200, b'{"partialSuccess":{"rejectedLogRecords":"1","errorMessage":"SECRET"}}'),
    (200, b"invalid json"),
])
def test_failed_delivery_does_not_change_local_output(monkeypatch, capsys, caplog, status, body):
    sink = _sink(monkeypatch, lambda request: _response(request, status, body))
    monkeypatch.setattr("cli_agent.security.audit.remote_audit_sink", lambda _: sink)
    try:
        audit = SecurityAudit("test")
        audit.emit("tool_result", "success")
        assert sink.close()
    finally:
        sink.close()
    assert json.loads(capsys.readouterr().err)["outcome"] == "success"
    assert sink.failed == 1
    assert "SECRET" not in caplog.text and "private server error" not in caplog.text


def test_blocked_transport_does_not_block_emit_and_queue_is_bounded(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def handler(request):
        entered.set()
        release.wait(5)
        return _response(request)

    monkeypatch.setattr(audit_remote, "_QUEUE_SIZE", 2)
    sink = _sink(monkeypatch, handler)
    line = '{"timestamp":"2026-01-01T00:00:00+00:00"}'
    try:
        sink.emit(line)
        assert entered.wait(2)
        for _ in range(10):
            sink.emit(line)
        assert sink.dropped == 8
        assert not sink.close(timeout=0.01)
    finally:
        release.set()
        assert sink.close()


def test_client_explicit_tls_and_no_environment_configuration(monkeypatch):
    options = {}
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://wrong.example.org")
    monkeypatch.setenv("TEST_AUDIT_TOKEN", "synthetic-token")
    monkeypatch.setattr(audit_remote.httpx, "Client", lambda **kwargs: options.update(kwargs))
    config = RemoteAuditConfig(enabled=True, endpoint=ENDPOINT, token_env="TEST_AUDIT_TOKEN")
    audit_remote._client(config)
    assert options["trust_env"] is False
    assert options["follow_redirects"] is False
    assert options["verify"].check_hostname
    assert options["verify"].verify_mode != 0
    assert options["headers"]["Authorization"] == "Bearer synthetic-token"


def test_missing_configured_token_fails_initialization(monkeypatch):
    monkeypatch.delenv("TEST_AUDIT_TOKEN", raising=False)
    config = RemoteAuditConfig(enabled=True, endpoint=ENDPOINT, token_env="TEST_AUDIT_TOKEN")
    with pytest.raises(ValueError, match="bearer token"):
        OtlpAuditSink(config)


def test_remote_still_receives_record_when_stderr_fails(monkeypatch):
    import sys

    requests = []

    def handler(request):
        requests.append(request)
        return _response(request)

    class BrokenStream:
        def write(self, line):
            raise OSError("synthetic write failure")

    sink = _sink(monkeypatch, handler)
    monkeypatch.setattr("cli_agent.security.audit.remote_audit_sink", lambda _: sink)
    try:
        audit = SecurityAudit("test")
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stderr", BrokenStream())
            audit.emit("policy_active", "active")
        assert sink.close()
    finally:
        sink.close()
    assert audit.write_failures == 1
    assert len(requests) == 1 and sink.failed == 0


def test_otlp_https_receiver_with_explicit_ca(tmp_path):
    """Real loopback TLS/HTTP transport, using a temporary self-signed test CA."""
    import ipaddress
    import ssl
    from datetime import datetime, timedelta, timezone
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    # Generate fresh TLS test material in-process using the existing dev
    # dependency, not a platform-specific OpenSSL executable or config.
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        ]), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=True,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(private_key, hashes.SHA256())
    )
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key.write_bytes(private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, json.loads(data)))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = f"https://127.0.0.1:{server.server_port}/v1/logs"
    line = '{"timestamp":"2026-01-01T00:00:00+00:00"}'
    try:
        untrusted = OtlpAuditSink(RemoteAuditConfig(enabled=True, endpoint=endpoint))
        try:
            untrusted.emit(line)
            assert untrusted.close(timeout=5)
            assert untrusted.failed == 1
            assert not received
        finally:
            untrusted.close()
        trusted = OtlpAuditSink(RemoteAuditConfig(
            enabled=True, endpoint=endpoint, ca_file=str(cert),
        ))
        try:
            trusted.emit(line)
            assert trusted.close(timeout=5)
            assert trusted.failed == 0
            assert received[0][0] == "/v1/logs"
            assert received[0][1]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["body"]["stringValue"] == line
        finally:
            trusted.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
