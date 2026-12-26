from __future__ import annotations

import ssl
import warnings
from datetime import datetime, timedelta, timezone

import certifi
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from cli_agent.security.tls import TlsTrustRule, create_tls_context


@pytest.fixture
def local_certificate(tmp_path):
    """Ephemeral self-signed test CA/server certificate, never a production key."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=True,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "test-cert.pem"
    key_path = tmp_path / "test-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    return cert_path, key_path


def handshake(client, server, *, hostname="localhost"):
    """Perform a real TLS handshake with OpenSSL using in-memory transports."""
    ci, co, si, so = (ssl.MemoryBIO() for _ in range(4))
    c = client.wrap_bio(ci, co, server_hostname=hostname)
    s = server.wrap_bio(si, so, server_side=True)
    done = [False, False]
    for _ in range(32):
        for i, peer in enumerate((c, s)):
            if not done[i]:
                try:
                    peer.do_handshake()
                    done[i] = True
                except ssl.SSLWantReadError:
                    pass
            source, target = (co, si) if i == 0 else (so, ci)
            data = source.read()
            if data:
                target.write(data)
        if all(done):
            return c.version()
    raise AssertionError("TLS handshake did not finish")


def server_context(local_certificate, version):
    cert, key = local_certificate
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        context.minimum_version = version
        context.maximum_version = version
    if version in (ssl.TLSVersion.TLSv1, ssl.TLSVersion.TLSv1_1):
        # Permit legacy ciphers on the test server only. The client must
        # reject these protocols regardless of server cipher settings.
        context.set_ciphers("DEFAULT:@SECLEVEL=0")
    return context


def trusted_client(monkeypatch, local_certificate):
    cert, _ = local_certificate
    monkeypatch.setattr(certifi, "where", lambda: str(cert))
    return create_tls_context()


def test_context_enforces_floor_and_verification(monkeypatch):
    # The explicit CA file preserves HTTPX trust_env=False semantics.
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/test-cert.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "/nonexistent/test-certs")
    ctx = create_tls_context()
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.maximum_version == ssl.TLSVersion.MAXIMUM_SUPPORTED
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname
    assert ctx.cert_store_stats()["x509_ca"] > 0
    assert create_tls_context() is not ctx


@pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1, ssl.TLSVersion.TLSv1_1])
def test_legacy_tls_rejected(monkeypatch, local_certificate, version):
    client = trusted_client(monkeypatch, local_certificate)
    server = server_context(local_certificate, version)
    with pytest.raises(ssl.SSLError):
        handshake(client, server)


@pytest.mark.parametrize(
    ("version", "negotiated"),
    [(ssl.TLSVersion.TLSv1_2, "TLSv1.2"),
     pytest.param(ssl.TLSVersion.TLSv1_3, "TLSv1.3",
                  marks=pytest.mark.skipif(not ssl.HAS_TLSv1_3, reason="TLS 1.3 unavailable"))],
)
def test_supported_tls_negotiates(monkeypatch, local_certificate, version, negotiated):
    assert handshake(
        trusted_client(monkeypatch, local_certificate),
        server_context(local_certificate, version),
    ) == negotiated


def test_untrusted_certificate_rejected(local_certificate):
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(create_tls_context(), server_context(local_certificate, ssl.TLSVersion.TLSv1_2))


def test_wrong_hostname_rejected(monkeypatch, local_certificate):
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(
            trusted_client(monkeypatch, local_certificate),
            server_context(local_certificate, ssl.TLSVersion.TLSv1_2),
            hostname="other.example",
        )


@pytest.mark.parametrize("include_defaults", [True, False])
def test_custom_ca_is_only_trusted_for_configured_host(local_certificate, include_defaults):
    cert, _ = local_certificate
    rule = TlsTrustRule("LOCALHOST.", str(cert), include_defaults)
    server = server_context(local_certificate, ssl.TLSVersion.TLSv1_2)
    ctx = create_tls_context("https://localhost:8001/mcp", (rule,))
    assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert handshake(ctx, server) == "TLSv1.2"
    assert ctx.cert_store_stats()["x509_ca"] == (
        create_tls_context().cert_store_stats()["x509_ca"] + 1 if include_defaults else 1
    )
    for other in ("other.example", "localhost.evil.example", "127.0.0.1"):
        with pytest.raises(ssl.SSLCertVerificationError):
            handshake(create_tls_context(f"https://{other}", (rule,)), server)
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(ctx, server, hostname="other.example")
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(create_tls_context("http://localhost", (rule,)), server)


def test_ca_snapshot_is_stable_until_policy_reload(local_certificate):
    cert, _ = local_certificate
    rule = TlsTrustRule("localhost", str(cert), False)
    cert_path, key_path = local_certificate
    server = server_context((cert_path, key_path), ssl.TLSVersion.TLSv1_2)
    cert.unlink()
    assert handshake(create_tls_context("https://localhost", (rule,)), server) == "TLSv1.2"
    with pytest.raises(ValueError, match="Cannot load TLS trust CA"):
        TlsTrustRule("localhost", str(cert), False)


@pytest.mark.parametrize("host", ["*.example.org", "https://example.org", "example.org:443", "", "a/b"])
def test_invalid_tls_trust_host(local_certificate, host):
    with pytest.raises(ValueError, match="exact hostname"):
        TlsTrustRule(host, str(local_certificate[0]))


def test_invalid_ca_material(tmp_path):
    path = tmp_path / "invalid.pem"
    path.write_text("not a certificate", encoding="ascii")
    with pytest.raises(ValueError, match="Cannot load TLS trust CA"):
        TlsTrustRule("localhost", str(path))
    with pytest.raises(ValueError, match="absolute path"):
        TlsTrustRule("localhost", "relative.pem")
    with pytest.raises(ValueError, match="boolean"):
        TlsTrustRule("localhost", str(path), "false")


def test_admin_tls_trust_policy(tmp_path, local_certificate):
    import json
    from cli_agent.settings.admin_config import load_admin_config

    config = tmp_path / "admin.toml"
    entry = (
        '[[network.tls_trust]]\n'
        'host = "demo-mcp"\n'
        f'ca_file = {json.dumps(str(local_certificate[0]))}\n'
        'include_default_cas = false\n'
    )
    prefix = '[network]\nmcp_allowed_hosts = ["demo-mcp"]\n'
    config.write_text(prefix + entry, encoding="utf-8")
    network = load_admin_config(config).network
    assert len(network.tls_trust) == 1
    assert network.tls_trust[0].host == "demo-mcp"
    assert not network.tls_trust[0].include_default_cas
    config.write_text(prefix + entry + entry, encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        load_admin_config(config)
    config.write_text('[network]\n' + entry, encoding="utf-8")
    with pytest.raises(ValueError, match="allowlist"):
        load_admin_config(config)
    config.write_text(prefix + entry + 'unknown = true\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid"):
        load_admin_config(config)


@pytest.mark.asyncio
async def test_web_redirect_reselects_ca_for_destination(monkeypatch, local_certificate):
    import httpx
    from cli_agent.context import web_context

    cert, _ = local_certificate
    rule = TlsTrustRule("demo-mcp", str(cert), False)
    seen = []
    real_client = httpx.AsyncClient

    def respond(request):
        if request.url.host == "demo-mcp":
            return httpx.Response(302, headers={
                "location": "https://other.example/page",
                "set-cookie": "session=demo; Path=/; Secure",
            })
        assert "cookie" not in request.headers
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="Hello from web.")

    def client(**kwargs):
        seen.append(kwargs["verify"].cert_store_stats()["x509_ca"])
        assert kwargs["trust_env"] is False
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(web_context.httpx, "AsyncClient", client)
    result = await web_context.fetch_web_context(
        "https://demo-mcp/start",
        allowed_hosts=("demo-mcp", "other.example"),
        tls_trust=(rule,),
    )
    assert result.final_url == "https://other.example/page"
    assert seen == [1, create_tls_context().cert_store_stats()["x509_ca"]]


@pytest.mark.asyncio
async def test_sdk_vision_preserves_effective_tls_snapshot(tmp_path, local_certificate):
    """Use the SDK-selected CA snapshot even after the original CA is removed."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cli_agent.sdk import AgentBuilder

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"id": "chatcmpl-vision", "object": "chat.completion", "created": 1700000000,
                               "model": "vision", "choices": [{"index": 0, "message": {"role": "assistant", "content": "vision answer"},
                                             "finish_reason": "stop"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    cert, key = local_certificate
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Use a non-default admin file and a CA that is exclusively trusted
        # for the chosen Vision host, not system roots or environment overrides.
        path = tmp_path / "admin-policy.toml"
        path.write_text(
            '[network]\nmodel_allowed_hosts=["localhost"]\n'
            '[[network.tls_trust]]\nhost="localhost"\n'
            f'ca_file={json.dumps(str(cert))}\ninclude_default_cas=false\n',
            encoding="utf-8",
        )
        (tmp_path / "picture.png").write_bytes(b"\x89PNG\r\n\x1a\nexample-image")

        async def approve(*_args):
            return True

        builder = AgentBuilder().with_admin_config(path=path).with_project_config(
            workspace=tmp_path, workspace_access="read", vision={
                "enabled": True, "provider": "openai", "model": "vision",
                "base_url": f"https://localhost:{server.server_address[1]}/v1",
            },
        ).with_approval_callback(approve)
        cert.unlink()
        async with builder.build() as agent:
            result = await agent.mcp.call_tool("os__analyze_image", path="picture.png", question="Question")
            assert not result.is_error
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize("mode", ["default", "extend", "replace"])
def test_managed_tls_does_not_open_or_use_ambient_keylog(monkeypatch, tmp_path, local_certificate, mode):
    # Compare verification policy against Python's ordinary default without
    # ambient diagnostics; do not make real network requests or log any keys.
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    reference = ssl.create_default_context(cafile=str(local_certificate[0]))
    monkeypatch.setattr(certifi, "where", lambda: str(local_certificate[0]))
    server = server_context(local_certificate, ssl.TLSVersion.TLSv1_2)
    target = tmp_path / "forbidden.keys"
    monkeypatch.setenv("SSLKEYLOGFILE", str(target))
    rules = () if mode == "default" else (
        TlsTrustRule("localhost", str(local_certificate[0]), mode == "extend"),
    )
    context = create_tls_context("https://localhost", rules)
    assert context.keylog_filename is None
    assert not target.exists()
    assert context.verify_flags == reference.verify_flags
    assert context.options == reference.options
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert handshake(context, server) == "TLSv1.2"
    assert not target.exists()
    # Ensure it is ignored even if opening the ambient path would fail.
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "missing-dir" / "keys"))
    assert create_tls_context("https://localhost", rules).keylog_filename is None
