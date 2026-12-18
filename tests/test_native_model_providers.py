"""Tests for native model providers and secure transport (Sub-PR 03)."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from cli_agent.native.models import create_native_model, create_secure_http_client
from cli_agent.security.network_policy import NetworkConfig
from cli_agent.settings.config import ModelConfig


def test_secure_client_disables_redirects_and_env_proxies() -> None:
    client = create_secure_http_client(
        "http://localhost:11434/v1",
        timeout=30.0,
    )
    assert client.follow_redirects is False
    assert client.trust_env is False
    assert client.timeout is not None


def test_create_native_model_rejects_disallowed_host() -> None:
    config = ModelConfig(
        provider="openai",
        model="gpt-4o",
        base_url="https://evil.example.com/v1",
    )
    network = NetworkConfig(model_allowed_hosts=("localhost",))
    with pytest.raises(ValueError, match="not allowed|nicht erlaubt"):
        create_native_model(config, network=network)


def test_create_native_model_rejects_unapproved_credential() -> None:
    config = ModelConfig(
        provider="openai",
        model="gpt-4o",
        base_url="https://api.openai.com/v1",
        api_key_env="UNAPPROVED_KEY",
    )
    network = NetworkConfig(model_allowed_hosts=("api.openai.com",))
    with pytest.raises(PermissionError, match="not administratively approved"):
        create_native_model(config, network=network)


def test_create_native_model_ollama_local_appends_v1() -> None:
    config = ModelConfig(
        provider="ollama",
        model="qwen3.5:9b",
        base_url="http://localhost:11434",
    )
    network = NetworkConfig()
    model = create_native_model(config, network=network)
    # The provider should expose the /v1 base URL.
    assert "/v1" in str(model.provider.base_url) or "/v1" in str(
        getattr(model.provider, "client", None) and model.provider.client.base_url
    )


def test_create_native_model_openai_with_approved_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    config = ModelConfig(
        provider="openai",
        model="gpt-4o",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
    )
    network = NetworkConfig(model_allowed_hosts=("api.openai.com",))
    from cli_agent.settings.admin_config import ModelCredentialRule

    rules = (
        ModelCredentialRule(
            provider="openai",
            host="api.openai.com",
            allowed_api_key_envs=("OPENAI_API_KEY",),
        ),
    )
    model = create_native_model(config, network=network, credential_rules=rules)
    assert model is not None
    assert "gpt-4o" in str(getattr(model, "model_name", model))
