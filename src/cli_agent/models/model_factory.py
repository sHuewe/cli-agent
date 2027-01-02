from __future__ import annotations

import os
from urllib.parse import urlsplit

from cli_agent.settings.admin_config import ModelCredentialRule
from cli_agent.settings.config import ModelConfig
from cli_agent.models.model import ModelClient, RetryingModelClient
from cli_agent.security.network_policy import LOCAL_HOSTS, NetworkConfig, validate_http_url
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
    max_response_bytes: int | None = None,
) -> ModelClient:
    network = network or NetworkConfig()
    validate_http_url(
        config.base_url,
        allowed_hosts=network.model_allowed_hosts,
        purpose="Model",
    )
    if config.provider == "ollama":
        if not urlsplit(config.base_url).path.rstrip("/").endswith("/v1"):
            raise ValueError(
                "Ollama now uses its OpenAI-compatible API. Set [model].base_url "
                "to the /v1 endpoint (e.g. http://localhost:11434/v1); "
                "configure context size on the Ollama server."
            )
        client_type = NativeOllamaClient
    elif config.provider == "openai":
        client_type = NativeOpenAIClient
    else:
        raise ValueError(f"Unbekannter Modell-Provider: {config.provider!r}")

    _validate_api_key_env(config, credential_rules)
    api_key = None
    if config.api_key_env:
        api_key = os.getenv(config.api_key_env)
        if not api_key:
            raise ValueError(
                "The configured credential environment variable "
                f"{config.api_key_env!r} is not set or is empty."
            )

    client = client_type(
        base_url=config.base_url,
        model=config.model,
        api_key=api_key,
        timeout=config.timeout,
        headers=config.headers,
        context_length=config.context_length,
        allowed_hosts=network.model_allowed_hosts,
        tls_trust=network.tls_trust,
        max_response_bytes=max_response_bytes,
    )
    if config.retry is not None:
        return RetryingModelClient(client, config.retry)
    return client
