"""TLS configuration for cli-agent's explicitly controlled HTTP transports."""
from __future__ import annotations

import ssl

import certifi


def create_tls_context() -> ssl.SSLContext:
    """Preserve HTTPX's default CA bundle with an explicit TLS 1.2 floor.

    HTTPX uses certifi when trust_env=False. Retain that trust store rather
    than silently switching to the platform's certificates or honoring
    user-provided SSL_CERT_FILE / SSL_CERT_DIR. Each client owns its context.
    Plain HTTP loopback requests do not perform a TLS handshake.
    """
    context = ssl.create_default_context(cafile=certifi.where())
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context
