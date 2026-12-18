import json

import pytest

from cli_agent.security.audit import SecurityAudit, record_security_event
from cli_agent.settings.admin_config import load_admin_config


def test_audit_policy_default_and_explicit_grant(tmp_path):
    path = tmp_path / "admin_config.toml"
    assert not load_admin_config(path).security_audit_enabled
    path.write_text('[security_audit]\nenabled = true\nrevision = "release-1"\n', encoding="utf-8")
    policy = load_admin_config(path)
    assert policy.security_audit_enabled is True
    assert policy.security_audit_revision == "release-1"


@pytest.mark.parametrize("body", ['enabled = "true"', 'revision = "contains spaces"', 'unexpected = true'])
def test_invalid_audit_policy_fails_closed(tmp_path, body):
    path = tmp_path / "admin_config.toml"
    path.write_text("[security_audit]\n" + body + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_admin_config(path)


def test_audit_disabled_and_metadata_only(capsys):
    class Owner:
        pass

    owner = Owner()
    record_security_event(owner, "tool_rejected", "unknown")
    assert not capsys.readouterr().err
    owner._security_audit = SecurityAudit("test-policy")
    identifier = "SYNTHETIC_SECRET\nfake event"
    record_security_event(owner, "tool_dispatch", "started", identifier=identifier)
    record_security_event(owner, "tool_result", "success", identifier=identifier)
    output = capsys.readouterr().err
    assert identifier not in output and "SYNTHETIC_SECRET" not in output
    records = [json.loads(line) for line in output.splitlines()]
    assert [r["sequence"] for r in records] == [1, 2]
    assert records[0]["identifier_sha256"] == records[1]["identifier_sha256"]
    assert records[0]["session"] == records[1]["session"]
    assert records[0]["policy_revision"] == "test-policy"


def test_audit_write_failure_is_counted_without_repeating_operation(monkeypatch, capsys):
    import sys

    class BrokenStream:
        def write(self, line):
            raise OSError("synthetic stream error")

    audit = SecurityAudit("test")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stderr", BrokenStream())
        audit.emit("tool_dispatch", "started")
    assert audit.write_failures == 1
    audit.emit("tool_result", "success")
    record = json.loads(capsys.readouterr().err)
    assert record["previous_write_failures"] == 1
    assert record["sequence"] == 2
    assert audit.write_failures == 0


def test_distributed_admin_config_enables_local_audit_only():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    policy = load_admin_config(root / "admin_config.example.toml")
    assert policy.security_audit_enabled is True
    assert policy.security_audit_remote.enabled is False
    assert policy.security_audit_remote.endpoint == ""


def test_windows_admin_setup_enables_local_audit_only():
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts" / "setup-admin-config.ps1").read_text(encoding="utf-8")
    template = script.split('$content = @"', 1)[1].split('"@', 1)[0]
    for name in ("modelHosts", "mcpAllowedHosts", "webAllowedHosts"):
        template = template.replace(f"$(Toml-Array ${name})", "[]")
    policy = tomllib.loads(template)
    assert policy["security_audit"]["enabled"] is True
    assert "remote" not in policy["security_audit"]
