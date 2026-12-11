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

from cli_agent.security.tls import create_tls_context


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
