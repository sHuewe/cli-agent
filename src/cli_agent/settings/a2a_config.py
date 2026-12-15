"""Administrative A2A identities and user-selected clients (no credentials in cards)."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from cli_agent.security.network_policy import NetworkConfig, validate_http_url
from cli_agent.security.tls import normalize_tls_host

CARD_PATH = "/.well-known/agent-card.json"
TOOL_PREFIX = "a2a__"


def _name(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", value):
        raise ValueError("A2A agent name must be a lowercase ASCII tool identifier (1-40 characters).")
    return value


def _url(value: object, *, card: bool = False) -> str:
    if not isinstance(value, str) or not value.isascii() or any(
        c.isspace() or ord(c) < 33 for c in value
    ) or any(c in value for c in "\\?#%"):
        raise ValueError("A2A URLs must be canonical HTTP(S) URLs without credentials, queries or fragments.")
    parsed = urlsplit(value)
    host = parsed.hostname
    if parsed.scheme not in {"https", "http"} or not host or normalize_tls_host(host) != host:
        raise ValueError("Invalid A2A URL host or scheme.")
    authority = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        if not 1 <= parsed.port <= 65535:
            raise ValueError("Invalid A2A URL port.")
        authority += f":{parsed.port}"
    if parsed.netloc != authority or not re.fullmatch(r"/[A-Za-z0-9._~/-]*", parsed.path):
        raise ValueError("Invalid A2A URL authority or path.")
    if "//" in parsed.path or any(p in {".", ".."} for p in parsed.path.split("/")):
        raise ValueError("A2A URLs must not contain ambiguous path segments.")
    if card and parsed.path != CARD_PATH:
        raise ValueError("A2A agent card URL must use /.well-known/agent-card.json.")
    return value


def _origin(url: str) -> tuple[str, str | None, int]:
    p = urlsplit(url)
    return p.scheme, p.hostname, p.port or (443 if p.scheme == "https" else 80)


@dataclass(frozen=True)
class A2AAgentConfig:
    name: str
    card_url: str
    enabled: bool = True
    timeout_seconds: float = 300

    def __post_init__(self) -> None:
        _name(self.name)
        _url(self.card_url, card=True)
        if type(self.enabled) is not bool:
            raise ValueError("A2A enabled must be a boolean.")
        if (type(self.timeout_seconds) not in {int, float}
                or not math.isfinite(self.timeout_seconds)
                or not 1 <= self.timeout_seconds <= 1800):
            raise ValueError("A2A timeout_seconds must be between 1 and 1800.")

    @property
    def tool_name(self) -> str:
        return f"{TOOL_PREFIX}{self.name}__ask"


@dataclass(frozen=True)
class TrustedA2AAgent:
    name: str
    card_url: str
    endpoint_url: str
    bearer_token_env: str
    allow_insecure_localhost: bool = False

    def __post_init__(self) -> None:
        _name(self.name)
        _url(self.card_url, card=True)
        _url(self.endpoint_url)
        if _origin(self.card_url) != _origin(self.endpoint_url):
            raise ValueError("An A2A card and endpoint must have the same origin.")
        if self.card_url == self.endpoint_url:
            raise ValueError("An A2A endpoint must be distinct from its card URL.")
        if type(self.allow_insecure_localhost) is not bool:
            raise ValueError("allow_insecure_localhost must be a boolean.")
        scheme, host, _ = _origin(self.card_url)
        if scheme == "http" and (
            not self.allow_insecure_localhost or host not in {"127.0.0.1", "::1"}
        ):
            raise ValueError("A2A requires HTTPS except explicitly enabled literal loopback HTTP.")
        if not isinstance(self.bearer_token_env, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*", self.bearer_token_env
        ):
            raise ValueError("A2A bearer_token_env must be an environment variable name.")


def _entries(values: object, cls: type) -> tuple:
    if not isinstance(values, list) or not all(isinstance(item, dict) for item in values):
        raise ValueError("A2A configuration must be an array of tables.")
    try:
        entries = tuple(cls(**item) for item in values)
    except TypeError:
        raise ValueError("Invalid or missing A2A configuration fields.") from None
    if len({item.name for item in entries}) != len(entries):
        raise ValueError("A2A agent names must be unique.")
    return entries


def parse_a2a_agents(values: object) -> tuple[A2AAgentConfig, ...]:
    return _entries(values, A2AAgentConfig)


def parse_trusted_a2a_agents(values: object, network: NetworkConfig) -> tuple[TrustedA2AAgent, ...]:
    if not isinstance(values, dict) or set(values) - {"agents"}:
        raise ValueError("Admin [a2a] supports only [[a2a.agents]].")
    agents = _entries(values.get("agents", []), TrustedA2AAgent)
    for agent in agents:
        for url in (agent.card_url, agent.endpoint_url):
            validate_http_url(url, allowed_hosts=network.a2a_allowed_hosts, purpose="A2A")
    return agents


def resolve_a2a_agents(
    selected: tuple[A2AAgentConfig, ...],
    trusted: tuple[TrustedA2AAgent, ...],
    network: NetworkConfig,
) -> tuple[tuple[A2AAgentConfig, TrustedA2AAgent], ...]:
    """Fail closed at the runtime boundary, including in-memory SDK objects."""
    if len({agent.name for agent in selected}) != len(selected):
        raise ValueError("A2A agent names must be unique.")
    if len({agent.name for agent in trusted}) != len(trusted):
        raise ValueError("Trusted A2A agent names must be unique.")
    result = []
    for agent in selected:
        if not agent.enabled:
            continue
        identity = next((p for p in trusted if p.name == agent.name and p.card_url == agent.card_url), None)
        if identity is None:
            raise ValueError(f"A2A agent {agent.name!r} is not authorized by admin policy.")
        for url in (identity.card_url, identity.endpoint_url):
            validate_http_url(url, allowed_hosts=network.a2a_allowed_hosts, purpose="A2A")
        result.append((agent, identity))
    return tuple(result)
