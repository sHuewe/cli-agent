"""Public-interface contracts use explicit isolated configs and a real provider."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from cli_agent.sdk import AgentBuilder
from cli_agent.settings import admin_config

from .harness import ScriptedProvider, serve_provider


@pytest.fixture
def provider():
    with serve_provider() as instance:
        yield instance
        instance.assert_complete()


@dataclass
class ContractEnvironment:
    root: Path
    workspace: Path
    config: Path
    admin: Path
    provider: ScriptedProvider

    def project(self, *, extra="", agent_options="", base_url=None):
        self.config.write_text(
            '[model]\nprovider = "openai"\nmodel = "contract-model"\n'
            f'base_url = {json.dumps(base_url or self.provider.url)}\n'
            'api_key_env = "CLI_AGENT_CONTRACT_KEY"\ntimeout = 5\n'
            '[logging]\nenabled = false\n'
            '[agent]\n' + agent_options + '\n' + extra,
            encoding="utf-8",
        )
        return self.config

    def policy(self, text=""):
        self.admin.write_text(text, encoding="utf-8")
        return self.admin

    def builder(self, **options):
        return (AgentBuilder().with_admin_config(path=self.admin)
                .with_project_config(path=self.config, workspace=self.workspace, **options))


@pytest.fixture
def contract(tmp_path, monkeypatch, provider):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    environment = ContractEnvironment(tmp_path, workspace, tmp_path / "config.toml",
                                      tmp_path / "admin_config.toml", provider)
    environment.project()
    environment.policy()
    monkeypatch.setenv("CLI_AGENT_CONTRACT_KEY", "synthetic-contract-key")
    # Redirect ONLY the machine policy's location for CLI/API/Flow entry points.
    # The real admin parser and enforcement are exercised; the developer's
    # actual machine configuration is never read, written or relaxed.
    monkeypatch.setattr(admin_config, "default_admin_config_file", lambda: environment.admin)
    # Legacy vision environment flags must not affect these tests.
    for key in ("VISION_MODEL", "VISION_BASE_URL", "VISION_PROVIDER", "VISION_API_KEY_ENV",
                "VISION_TIMEOUT", "CLI_AGENT_VISION_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    return environment
