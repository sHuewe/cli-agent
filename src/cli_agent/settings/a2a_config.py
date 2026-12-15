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
    """Optional admin credential binding, not a discovery registration."""
    name: str
    url: str
    bearer_token_env: str

    def __post_init__(self) -> None:
        _name(self.name)
        _url(self.url)
        if urlsplit(self.url).path == CARD_PATH:
            raise ValueError("A2A credentials must be bound to an RPC endpoint.")
        if not isinstance(self.bearer_token_env, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*", self.bearer_token_env
        ):
            raise ValueError("A2A bearer credential must name an environment variable.")


def validate_a2a_url(url: str, network: NetworkConfig, *, card: bool = False) -> str:
    _url(url, card=card)
    scheme, host, _ = _origin(url)
    if scheme == "http" and host not in {"127.0.0.1", "::1"}:
        raise ValueError("A2A requires HTTPS except literal loopback HTTP.")
    return validate_http_url(url, allowed_hosts=network.a2a_allowed_hosts, purpose="A2A")


def validate_a2a_endpoint(url: str, card_url: str, network: NetworkConfig) -> str:
    validate_a2a_url(url, network)
    if _origin(url) != _origin(card_url) or urlsplit(url).path == CARD_PATH:
        raise ValueError("A2A RPC endpoint must be distinct from and on the same origin as its card.")
    return url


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


def validate_trusted_a2a_agents(agents: tuple[TrustedA2AAgent, ...], network: NetworkConfig) -> None:
    if len({agent.name for agent in agents}) != len(agents):
        raise ValueError("Trusted A2A agent names must be unique.")
    for agent in agents:
        validate_a2a_url(agent.url, network)


def parse_trusted_a2a_agents(values: object, network: NetworkConfig) -> tuple[TrustedA2AAgent, ...]:
    if not isinstance(values, dict) or set(values) - {"trusted_agents"}:
        raise ValueError("Admin [a2a] supports only [[a2a.trusted_agents]].")
    raw = values.get("trusted_agents", [])
    if not isinstance(raw, list):
        raise ValueError("A2A trusted_agents must be an array of tables.")
    agents = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) != {"name", "url", "from_env"}:
            raise ValueError("Invalid A2A trusted agent fields.")
        env = entry["from_env"]
        if not isinstance(env, dict) or set(env) != {"authentication"}:
            raise ValueError("A2A from_env requires authentication.")
        authentication = env["authentication"]
        if not isinstance(authentication, dict) or set(authentication) != {"bearer"}:
            raise ValueError("A2A authentication requires a bearer environment variable.")
        agents.append(TrustedA2AAgent(entry["name"], entry["url"], authentication["bearer"]))
    result = tuple(agents)
    validate_trusted_a2a_agents(result, network)
    return result


def resolve_a2a_agents(
    selected: tuple[A2AAgentConfig, ...],
    trusted: tuple[TrustedA2AAgent, ...],
    network: NetworkConfig,
) -> tuple[tuple[A2AAgentConfig, TrustedA2AAgent | None], ...]:
    """Authorize discovery by host; credentials are optional and endpoint-bound."""
    if len({agent.name for agent in selected}) != len(selected):
        raise ValueError("A2A agent names must be unique.")
    validate_trusted_a2a_agents(trusted, network)
    result = []
    for agent in selected:
        if not agent.enabled:
            continue
        validate_a2a_url(agent.card_url, network, card=True)
        identity = next((p for p in trusted if p.name == agent.name), None)
        result.append((agent, identity))
    return tuple(result)
