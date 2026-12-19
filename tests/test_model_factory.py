from __future__ import annotations

import pytest

from cli_agent.settings.admin_config import ModelCredentialRule
from cli_agent.settings.config import ModelConfig
from cli_agent.models.model_factory import create_model_client
from cli_agent.security.network_policy import NetworkConfig
from cli_agent.native.provider import NativeOpenAIClient


def test_openai_client_uses_configured_api_key_env_for_localhost(monkeypatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "secret")
    client = create_model_client(ModelConfig(provider="openai", model="test-model", base_url="http://localhost:8000/v1", api_key_env="LLM_API_KEY"))
    assert isinstance(client, NativeOpenAIClient)
    assert client.api_key == "secret"


def test_openai_client_rejects_missing_configured_api_key_env(monkeypatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    with pytest.raises(ValueError, match="not set or is empty"):
        create_model_client(
            ModelConfig(
                provider="openai",
                model="test-model",
                base_url="http://localhost:8000/v1",
                api_key_env="LLM_API_KEY",
            )
        )


def test_openai_client_uses_no_api_key_without_api_key_env() -> None:
    client = create_model_client(ModelConfig(provider="openai", model="test-model", base_url="http://localhost:8000/v1"))
    assert client.api_key is None


def test_remote_model_rejects_unapproved_api_key_environment(monkeypatch) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-leak")
    with pytest.raises(PermissionError, match="not administratively approved"):
        create_model_client(
            ModelConfig(provider="openai", model="test", base_url="https://llm.internal/v1", api_key_env="AWS_SECRET_ACCESS_KEY"),
            network=NetworkConfig(model_allowed_hosts=("llm.internal",)),
        )


def test_remote_model_accepts_host_bound_api_key_environment(monkeypatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "approved-secret")
    client = create_model_client(
        ModelConfig(provider="openai", model="test", base_url="https://llm.internal/v1", api_key_env="LLM_API_KEY"),
        network=NetworkConfig(model_allowed_hosts=("llm.internal",)),
        credential_rules=(ModelCredentialRule(provider="openai", host="llm.internal", allowed_api_key_envs=("LLM_API_KEY",)),),
    )
    assert client.api_key == "approved-secret"


@pytest.mark.parametrize("value", [None, ""])
def test_remote_model_rejects_missing_or_empty_approved_api_key_environment(monkeypatch, value) -> None:
    if value is None:
        monkeypatch.delenv("LLM_API_KEY", raising=False)
    else:
        monkeypatch.setenv("LLM_API_KEY", value)

    with pytest.raises(ValueError, match="not set or is empty"):
        create_model_client(
            ModelConfig(
                provider="openai",
                model="test",
                base_url="https://llm.internal/v1",
                api_key_env="LLM_API_KEY",
            ),
            network=NetworkConfig(model_allowed_hosts=("llm.internal",)),
            credential_rules=(
                ModelCredentialRule(
                    provider="openai",
                    host="llm.internal",
                    allowed_api_key_envs=("LLM_API_KEY",),
                ),
            ),
        )


def test_credential_rule_is_bound_to_host(monkeypatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "secret")
    with pytest.raises(PermissionError):
        create_model_client(
            ModelConfig(provider="openai", model="test", base_url="https://other.internal/v1", api_key_env="LLM_API_KEY"),
            network=NetworkConfig(model_allowed_hosts=("other.internal",)),
            credential_rules=(ModelCredentialRule(provider="openai", host="llm.internal", allowed_api_key_envs=("LLM_API_KEY",)),),
        )


def test_model_endpoint_must_be_allowlisted() -> None:
    with pytest.raises(ValueError, match="nicht erlaubt"):
        create_model_client(ModelConfig(provider="openai", model="test-model", base_url="https://provider.example/v1"))


def test_model_endpoint_can_use_an_explicit_internal_host() -> None:
    client = create_model_client(ModelConfig(provider="openai", model="test-model", base_url="https://llm.internal/v1"), network=NetworkConfig(model_allowed_hosts=("llm.internal",)))
    assert isinstance(client, NativeOpenAIClient)


def test_model_factory_passes_context_length() -> None:
    client = create_model_client(ModelConfig(provider="openai", model="test-model", base_url="http://localhost:8000/v1", context_length=262_144))
    assert client.context_length == 262_144


def test_default_model_config_selects_native_ollama():
    from cli_agent.native.provider import NativeOllamaClient

    client = create_model_client(ModelConfig())
    assert isinstance(client, NativeOllamaClient)
    assert client.base_url == "http://localhost:11434/v1"


@pytest.mark.parametrize("path", ["", "/api/chat", "/v1/chat/completions"])
def test_legacy_or_complete_ollama_api_path_requires_explicit_migration(path):
    with pytest.raises(ValueError, match="/v1 endpoint"):
        create_model_client(ModelConfig(base_url="http://localhost:11434" + path))


@pytest.mark.parametrize("grant_provider,allowed", [("ollama", True), ("openai", False)])
def test_ollama_credential_grant_from_admin_file_is_provider_bound(tmp_path, monkeypatch, grant_provider, allowed):
    from cli_agent.settings.admin_config import load_admin_config
    from cli_agent.native.provider import NativeOllamaClient

    monkeypatch.setenv("OLLAMA_TEST_KEY", "approved-test-key")
    admin_path = tmp_path / "admin.toml"
    admin_path.write_text(
        '[network]\nmodel_allowed_hosts = ["llm.internal"]\n'
        f'[[model.credentials]]\nprovider = "{grant_provider}"\nhost = "llm.internal"\n'
        'allowed_api_key_envs = ["OLLAMA_TEST_KEY"]\n', encoding="utf-8",
    )
    admin = load_admin_config(admin_path)
    config = ModelConfig(base_url="https://llm.internal/v1", api_key_env="OLLAMA_TEST_KEY")
    kwargs = {"network": admin.network, "credential_rules": admin.model_credentials}
    if not allowed:
        with pytest.raises(PermissionError, match="not administratively approved"):
            create_model_client(config, **kwargs)
    else:
        client = create_model_client(config, **kwargs)
        assert isinstance(client, NativeOllamaClient)
        assert client.api_key == "approved-test-key"
