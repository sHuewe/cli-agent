"""Host-scoped TLS trust for cli-agent's explicitly controlled HTTP transports."""
from __future__ import annotations

import ipaddress
import re
import ssl
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import certifi

MAX_CA_FILE_BYTES = 1_048_576


def normalize_tls_host(host: str) -> str:
    """Accept an exact ASCII DNS name (including single labels) or IP address."""
    if not isinstance(host, str) or not host.strip():
        raise ValueError("TLS trust host must be an exact hostname or IP address.")
    normalized = host.strip().lower().rstrip(".")
    try:
        ipaddress.ip_address(normalized)
        if "%" not in normalized:
            return normalized
    except ValueError:
        pass
    if len(normalized) > 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in normalized.split(".")
    ):
        raise ValueError("TLS trust host must be an exact hostname or IP address.")
    return normalized


@dataclass(frozen=True)
class TlsTrustRule:
    host: str
    ca_file: str
    include_default_cas: bool = True
    # Snapshot administrator-controlled trust material at configuration load.
    ca_pem: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", normalize_tls_host(self.host))
        if not isinstance(self.ca_file, str) or not Path(self.ca_file).is_absolute():
            raise ValueError("TLS trust ca_file must be an absolute path.")
        if type(self.include_default_cas) is not bool:
            raise ValueError("TLS trust include_default_cas must be a boolean.")
        try:
            path = Path(self.ca_file)
            if not path.is_file():
                raise ValueError("Not a regular CA file.")
            with path.open("rb") as handle:
                data = handle.read(MAX_CA_FILE_BYTES + 1)
            if len(data) > MAX_CA_FILE_BYTES:
                raise ValueError("CA file exceeds size limit.")
            pem = data.decode("ascii")
            probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            probe.load_verify_locations(cadata=pem)
            if not probe.cert_store_stats()["x509_ca"]:
                raise ValueError("No CA certificate in file.")
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot load TLS trust CA for host {self.host!r}.") from exc
        object.__setattr__(self, "ca_pem", pem)


def create_tls_context(
    url: str | None = None,
    tls_trust: tuple[TlsTrustRule, ...] = (),
) -> ssl.SSLContext:
    """Use certifi by default; add or replace roots only for the target HTTPS host.

    Callers must scope the client to the selected URL host and must select a
    fresh context for redirects to another host. Environment CA overrides
    remain ignored; certificate and hostname verification are never disabled.
    Do not let SSLKEYLOGFILE create a transport-key log.
    """
    if tls_trust and url is None:
        raise ValueError("Host-scoped TLS trust requires a target URL.")
    rule = None
    if url is not None:
        target = urlsplit(url)
        if target.scheme.lower() == "https":
            hostname = (target.hostname or "").lower().rstrip(".")
            rule = next((item for item in tls_trust if item.host == hostname), None)
    # create_default_context also honors SSLKEYLOGFILE, opening a log file
    # during construction. Build the client context directly; do not mutate
    # process-global environment variables (other sessions may be active).
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # Match CPython's create_default_context verification flags on 3.13+
    # as well as the older supported minors.
    if sys.version_info >= (3, 13):
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN | ssl.VERIFY_X509_STRICT
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if rule is None or rule.include_default_cas:
        context.load_verify_locations(cafile=certifi.where())
    if rule is not None:
        context.load_verify_locations(cadata=rule.ca_pem)
    return context
