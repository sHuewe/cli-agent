import importlib.util
import json
from pathlib import Path

import pytest


def _load(name):
    path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_evidence_report_never_marks_missing_or_failed_jobs_complete(tmp_path, monkeypatch):
    module = _load("security_evidence_report")
    needs = {job: {"result": "success"} for job in module.REQUIRED_JOBS}
    sha = "a" * 40
    report = module.build_report(tmp_path, sha, needs, "1.1.0")
    assert not report["complete"] and report["missing"]
    for name in module.expected_files(sha):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        content = {"results": [], "errors": []}
        if name.endswith("/coverage.json"):
            content = {"totals": {"num_statements": 10, "covered_lines": 9,
                                  "num_branches": 4, "covered_branches": 3,
                                  "percent_covered": 85.7}}
        elif name.endswith("/pip-audit.json"):
            content = {"dependencies": [{"name": "synthetic", "vulns": []}]}
        if name.endswith(".xml"):
            path.write_text('<testsuites><testsuite tests="4" failures="0" errors="0" skipped="1"/></testsuites>', encoding="utf-8")
        else:
            path.write_text(json.dumps(content), encoding="utf-8")
    package = tmp_path / f"cli-agent-package-{sha}"
    for name in ("test.whl", "test.tar.gz"):
        (package / name).write_bytes(b"synthetic")
    report = module.build_report(tmp_path, sha, needs, "1.1.0")
    assert report["complete"] and report["bandit_unresolved_findings"] == 0
    assert all(len(entry["sha256"]) == 64 for entry in report["artifacts"])
    assert report["summaries"]["adversarial"]["ubuntu-latest"]["tests"] == 4
    assert report["summaries"]["optimized_security"]["windows-latest"]["tests"] == 4
    bandit = tmp_path / f"static-security-{sha}/bandit.json"
    bandit.write_text(json.dumps({"errors": [], "results": [{"test_id": "B101"}]}), encoding="utf-8")
    unresolved = module.build_report(tmp_path, sha, needs, "1.1.0")
    assert not unresolved["complete"] and unresolved["bandit_unresolved_findings"] == 1
    bandit.write_text(json.dumps({"errors": [], "results": []}), encoding="utf-8")
    junit = tmp_path / f"adversarial-security-ubuntu-latest-{sha}/adversarial.xml"
    junit.write_text("<invalid/>", encoding="utf-8")
    invalid = module.build_report(tmp_path, sha, needs, "1.1.0")
    assert not invalid["complete"] and invalid["invalid_or_failed_evidence"]
    junit.write_text('<testsuite tests="1" failures="0" errors="0" skipped="0"/>', encoding="utf-8")
    needs["secret-security"]["result"] = "failure"
    assert not module.build_report(tmp_path, sha, needs, "1.1.0")["complete"]
    needs["secret-security"]["result"] = "success"
    needs["compatibility-test"]["result"] = "skipped"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/feature/example")
    assert not module.build_report(tmp_path, sha, needs, "1.1.0")["complete"]
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    assert not module.build_report(tmp_path, sha, needs, "1.1.0")["complete"]
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    assert not module.build_report(tmp_path, sha, needs, "1.1.0")["complete"]
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v1.1.0")
    assert not module.build_report(tmp_path, sha, needs, "1.1.0")["complete"]
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/42/merge")
    assert not module.build_report(tmp_path, sha, needs, "1.1.0")["complete"]


def test_static_scanner_rejects_incomplete_results_and_preserves_findings():
    module = _load("validate_static_security")
    report = {"errors": [], "results": [{"code": "synthetic secret", "test_id": "B101"}],
              "metrics": {"_totals": {"loc": 1}}}
    assert module.validate(report, 1)["results"] == [{"test_id": "B101"}]
    with pytest.raises(ValueError):
        module.validate(report, 0)
    with pytest.raises(ValueError):
        module.validate({**report, "errors": ["scan failure"]}, 1)
    with pytest.raises(ValueError):
        module.validate({**report, "metrics": {}}, 1)


def test_static_gate_preserves_findings_and_returns_failure(tmp_path):
    module = _load("validate_static_security")
    source, target = tmp_path / "source.json", tmp_path / "report.json"
    report = {"errors": [], "results": [{"code": "synthetic", "test_id": "B101"}],
              "metrics": {"_totals": {"loc": 1}}}
    source.write_text(json.dumps(report), encoding="utf-8")
    assert module.main(source, target, 1) == 1
    assert json.loads(target.read_text(encoding="utf-8"))["results"] == [{"test_id": "B101"}]
    report["results"] = []
    source.write_text(json.dumps(report), encoding="utf-8")
    assert module.main(source, target, 0) == 0
