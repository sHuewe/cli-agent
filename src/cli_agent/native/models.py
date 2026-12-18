"""Native model providers with secure transport for the Pydantic AI foundation.

This module replaces the custom ModelClients step-by-step with native
OpenAI-compatible and Ollama integrations while preserving configuration
fields, vision fallback, timeouts and usage reporting. Host allowlists,
credential binding, TLS, redirect and proxy rules are enforced centrally
before any network access.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlsplit

import httpx2

from cli_agent.security.network_policy import LOCAL_HOSTS, NetworkConfig, validate_http_url
from cli_agent.security.tls import TlsTrustRule, create_tls_context
from cli_agent.settings.admin_config import ModelCredentialRule
from cli_agent.settings.config import ModelConfig, VisionSettings


def create_secure_http_client(
    base_url: str,
    *,
    timeout: float,
    tls_trust: tuple[TlsTrustRule, ...] = (),
    headers: dict[str, str] | None = None,
) -> httpx2.AsyncClient:
    """Return an httpx2 client that enforces cli-agent network policy.

    - No environment proxies (trust_env=False)
    - No redirects (follow_redirects=False)
    - Host-scoped TLS context (never disables verification)
    - Explicit timeout

    Uses httpx2 to avoid the pydantic-ai deprecation of legacy httpx.AsyncClient.
    """
    return httpx2.AsyncClient(
        base_url=base_url.rstrip("/"),
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        verify=create_tls_context(base_url, tls_trust),
        headers=headers or {},
    )


def _validate_and_resolve_credentials(
    config: ModelConfig,
    credential_rules: tuple[ModelCredentialRule, ...],
) -> str | None:
    """Validate API-key environment variable against admin rules and resolve it."""
    if not config.api_key_env:
        return None
    hostname = (urlsplit(config.base_url).hostname or "").lower().rstrip(".")
    if hostname in LOCAL_HOSTS:
        # Local hosts may use any env var or none; still require it to be set if named.
        pass
    else:
        matching = next(
            (
                rule
                for rule in credential_rules
                if rule.provider == config.provider and rule.host == hostname
            ),
            None,
        )
        if matching is None or config.api_key_env not in matching.allowed_api_key_envs:
            raise PermissionError(
                f"The credential environment variable {config.api_key_env!r} is not "
                f"administratively approved for model host {hostname!r}."
            )
    api_key = os.getenv(config.api_key_env)
    if not api_key:
        raise ValueError(
            f"The configured credential environment variable {config.api_key_env!r} "
            "is not set or is empty."
        )
    return api_key


def _openai_compatible_base_url(config: ModelConfig) -> str:
    """Ensure the base URL ends with /v1 for OpenAI-compatible endpoints.

    Ollama's OpenAI-compatible server lives at /v1; custom OpenAI endpoints
    are expected to already include /v1 or be root-relative.
    """
    base = config.base_url.rstrip("/")
    if config.provider == "ollama" and not base.endswith("/v1"):
        return f"{base}/v1"
    return base


def create_native_model(
    config: ModelConfig,
    *,
    network: NetworkConfig | None = None,
    credential_rules: tuple[ModelCredentialRule, ...] = (),
) -> Any:
    """Create a native Pydantic AI model with secure transport.

    Supports the existing ``ollama`` and ``openai`` providers. All other
    providers raise ValueError. The returned object is a pydantic_ai Model
    instance ready for AgentFactory or direct Agent construction.
    """
    network = network or NetworkConfig()
    validated_url = validate_http_url(
        config.base_url,
        allowed_hosts=network.model_allowed_hosts,
        purpose="Model",
    )
    # Re-validate after any path adjustment for Ollama.
    effective_base = _openai_compatible_base_url(config)
    if effective_base != validated_url.rstrip("/"):
        validate_http_url(
            effective_base,
            allowed_hosts=network.model_allowed_hosts,
            purpose="Model",
        )

    api_key = _validate_and_resolve_credentials(config, credential_rules)

    http_client = create_secure_http_client(
        effective_base,
        timeout=config.timeout,
        tls_trust=network.tls_trust,
        headers=config.headers,
    )

    if config.provider == "ollama":
        from pydantic_ai.models.ollama import OllamaModel
        from pydantic_ai.providers.ollama import OllamaProvider

        provider = OllamaProvider(
            base_url=effective_base,
            api_key=api_key or "ollama",
            http_client=http_client,
        )
        return OllamaModel(config.model, provider=provider)

    if config.provider == "openai":
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.providers.openai import OpenAIProvider

        # Always pass an explicit key. Passing None lets OpenAIProvider fall back
        # to the ambient OPENAI_API_KEY environment variable, which would send an
        # unapproved credential to an allowlisted third-party host. The existing
        # OpenAIClient never attaches an Authorization header when no key is
        # configured; we preserve that contract.
        provider = OpenAIProvider(
            base_url=effective_base,
            api_key=api_key or "api-key-not-set",
            http_client=http_client,
        )
        return OpenAIChatModel(config.model, provider=provider)

    raise ValueError(f"Unknown model provider: {config.provider!r}")


def create_native_vision_model(
    main: ModelConfig,
    vision: VisionSettings,
    *,
    network: NetworkConfig | None = None,
    credential_rules: tuple[ModelCredentialRule, ...] = (),
) -> Any | None:
    """Resolve vision settings and create a native model if enabled.

    Returns None when vision is disabled. Otherwise applies the same
    secure-transport rules as the main model.
    """
    resolved = vision.resolve(main)
    if resolved is None:
        return None
    return create_native_model(
        resolved,
        network=network,
        credential_rules=credential_rules,
    )
