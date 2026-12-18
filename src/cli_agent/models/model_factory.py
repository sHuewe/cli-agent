from __future__ import annotations

import os
from urllib.parse import urlsplit

from cli_agent.settings.admin_config import ModelCredentialRule
from cli_agent.settings.config import ModelConfig
from cli_agent.models.model import ModelClient
from cli_agent.security.network_policy import LOCAL_HOSTS, NetworkConfig, validate_http_url
from cli_agent.models.ollama import OllamaClient
from cli_agent.native.provider import NativeOpenAIClient, NativeOllamaClient


def _validate_api_key_env(
    config: ModelConfig,
    credential_rules: tuple[ModelCredentialRule, ...],
) -> None:
    if not config.api_key_env:
        return
    hostname = (urlsplit(config.base_url).hostname or "").lower().rstrip(".")
    if hostname in LOCAL_HOSTS:
        return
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
            f"The credential environment variable {config.api_key_env!r} is not administratively approved for "
            f"model host {hostname!r}."
        )


def create_model_client(
    config: ModelConfig,
    *,
    network: NetworkConfig | None = None,
    credential_rules: tuple[ModelCredentialRule, ...] = (),
) -> ModelClient:
    network = network or NetworkConfig()
    validate_http_url(
        config.base_url,
        allowed_hosts=network.model_allowed_hosts,
        purpose="Model",
    )
    if config.provider == "ollama":
        if urlsplit(config.base_url).path.rstrip("/").endswith("/v1"):
            # Explicit selection of Ollama's OpenAI-compatible API; the old
            # /api/chat configuration retains its transport and context options.
            _validate_api_key_env(config, credential_rules)
            api_key = os.getenv(config.api_key_env) if config.api_key_env else None
            if config.api_key_env and not api_key:
                raise ValueError(f"Missing configured credential {config.api_key_env!r}.")
            return NativeOllamaClient(
                base_url=config.base_url, model=config.model, api_key=api_key,
                timeout=config.timeout, headers=config.headers, context_length=config.context_length,
                allowed_hosts=network.model_allowed_hosts, tls_trust=network.tls_trust,
            )
        return OllamaClient(
            base_url=config.base_url,
            model=config.model,
            timeout=config.timeout,
            context_length=config.context_length,
            allowed_hosts=network.model_allowed_hosts,
            tls_trust=network.tls_trust,
        )

    if config.provider == "openai":
        _validate_api_key_env(config, credential_rules)
        api_key = None
        if config.api_key_env:
            api_key = os.getenv(config.api_key_env)
            if not api_key:
                raise ValueError(
                    "The configured credential environment variable "
                    f"{config.api_key_env!r} is not set or is empty."
                )

        return NativeOpenAIClient(
            base_url=config.base_url,
            model=config.model,
            api_key=api_key,
            timeout=config.timeout,
            headers=config.headers,
            context_length=config.context_length,
            allowed_hosts=network.model_allowed_hosts,
            tls_trust=network.tls_trust,
        )

    raise ValueError(f"Unbekannter Modell-Provider: {config.provider!r}")
