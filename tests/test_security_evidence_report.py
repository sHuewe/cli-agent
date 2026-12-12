import importlib.util
from pathlib import Path

import pytest


def _load(name):
    path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_evidence_report_never_marks_missing_or_failed_jobs_complete(tmp_path):
    module = _load("security_evidence_report")
    needs = {job: {"result": "success"} for job in module.REQUIRED_JOBS}
    sha = "a" * 40
    report = module.build_report(tmp_path, sha, needs, "1.1.0")
    assert not report["complete"] and report["missing"]
    for name in module.expected_files(sha):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"results":[]}', encoding="utf-8")
    package = tmp_path / f"cli-agent-package-{sha}"
    for name in ("test.whl", "test.tar.gz"):
        (package / name).write_bytes(b"synthetic")
    report = module.build_report(tmp_path, sha, needs, "1.1.0")
    assert report["complete"] and report["bandit_advisory_findings"] == 0
    assert all(len(entry["sha256"]) == 64 for entry in report["artifacts"])
    needs["secret-security"]["result"] = "failure"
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
