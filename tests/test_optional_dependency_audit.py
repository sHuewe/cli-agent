"""Validate advisory status without hiding incomplete scanner results."""
import runpy
from pathlib import Path

import pytest

validate_report = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts" / "check_optional_dependency_audit.py")
)["validate_report"]

INVENTORY = [{"name": "Chroma_DB", "version": "1.0"}]


def report(vulns):
    return {"dependencies": [{"name": "chroma-db", "version": "1.0", "vulns": vulns}]}


def test_complete_advisory_scan_with_findings():
    assert validate_report(INVENTORY, report([{"id": "CVE-test"}]), 1) == {"chroma-db": 1}


def test_complete_clean_scan():
    assert validate_report(INVENTORY, report([]), 0) == {}


@pytest.mark.parametrize("data,status", [
    ({}, 1),
    ({"dependencies": []}, 0),
    ({"dependencies": [{"name": "chroma-db", "skip_reason": "unavailable"}]}, 1),
    ({"dependencies": [{"name": "chroma-db", "version": "2.0", "vulns": []}]}, 0),
    (report([]), 1),
    (report([{"id": "CVE-test"}]), 0),
    (report([{"id": "CVE-test"}]), 2),
    (report([{}]), 1),
    ({"dependencies": report([])["dependencies"] * 2}, 0),
])
def test_incomplete_or_failed_scan_is_rejected(data, status):
    with pytest.raises(ValueError):
        validate_report(INVENTORY, data, status)


@pytest.mark.parametrize("profile,package", [("rag", "chromadb"), ("lance", "lancedb")])
@pytest.mark.parametrize("has_findings", [False, True])
def test_optional_profile_reports_its_own_findings(monkeypatch, tmp_path, capsys, profile, package, has_findings):
    import json
    import sys

    script = Path(__file__).resolve().parents[1] / "scripts" / "check_optional_dependency_audit.py"
    inventory = tmp_path / "inventory.json"
    audit = tmp_path / "audit.json"
    summary = tmp_path / "summary.md"
    item = {"name": package, "version": "1.0"}
    inventory.write_text(json.dumps([item]), encoding="utf-8")
    audit.write_text(json.dumps({"dependencies": [
        {**item, "vulns": [{"id": "CVE-test"}] if has_findings else []},
    ]}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(sys, "argv", [str(script), str(inventory), str(audit),
                                      str(int(has_findings)), "--profile", profile])
    runpy.run_path(str(script), run_name="__main__")
    assert f"Optional RAG audit ({profile})" in summary.read_text(encoding="utf-8")
    assert ("::warning" in capsys.readouterr().out) is has_findings
    assert "not approve" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("profile,wrong_package", [("rag", "lancedb"), ("lance", "chromadb")])
def test_complete_scan_of_wrong_profile_fails(monkeypatch, tmp_path, profile, wrong_package):
    import json
    import sys

    script = Path(__file__).resolve().parents[1] / "scripts" / "check_optional_dependency_audit.py"
    inventory = tmp_path / "inventory.json"
    audit = tmp_path / "audit.json"
    item = {"name": wrong_package, "version": "1.0"}
    inventory.write_text(json.dumps([item]), encoding="utf-8")
    audit.write_text(json.dumps({"dependencies": [{**item, "vulns": []}]}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(script), str(inventory), str(audit), "0", "--profile", profile])
    with pytest.raises(SystemExit, match="Expected dependency"):
        runpy.run_path(str(script), run_name="__main__")


def test_optional_audit_has_distinct_locked_profiles_on_both_platforms():
    import yaml

    workflow = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "optional-rag-audit.yml"
    job = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["optional-rag-audit"]
    assert set(job["strategy"]["matrix"]["profile"]) == {"rag", "lance"}
    assert set(job["strategy"]["matrix"]["os"]) == {"ubuntu-latest", "windows-latest"}
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    assert 'uv sync --frozen --no-dev --no-install-project --extra "$AUDIT_PROFILE"' in commands
    assert 'pip-audit --strict' in commands
    assert '--profile "$AUDIT_PROFILE"' in commands
    assert "continue-on-error" not in job
    assert all("continue-on-error" not in step for step in job["steps"])
    assert any("matrix.profile" in step.get("with", {}).get("name", "") for step in job["steps"])
