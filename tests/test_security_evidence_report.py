import importlib.util
import json
import shutil
from pathlib import Path

import pytest


def _load(name):
    path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def scripts_import_path(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))


@pytest.fixture
def evidence_fixture(tmp_path):
    import release_artifacts as artifacts

    module = _load("security_evidence_report")
    needs = {job: {"result": "success"} for job in module.REQUIRED_JOBS}
    sha = "a" * 40
    lockfile = tmp_path / "uv.lock"
    lockfile.write_text("synthetic lockfile", encoding="utf-8")
    kwargs = {"lockfile": lockfile, "build_artifact_id": "123", "package_artifact_id": "456"}

    def report(**overrides):
        return module.build_report(
            tmp_path, sha, needs, "1.1.0", **(kwargs | overrides),
        )

    assert not report()["complete"] and report()["missing"]

    for name in module.expected_files(sha):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        content = {"results": [], "errors": []}
        if name.endswith("/coverage.json"):
            content = {"totals": {"num_statements": 10, "covered_lines": 9,
                                  "num_branches": 4, "covered_branches": 3,
                                  "percent_covered": 85.7}}
        elif name.endswith("/pip-audit.json"):
            content = {"dependencies": [{"name": "Synthetic_Pkg", "version": "1.0", "vulns": []}]}
        elif name.startswith("dependency-audit-") and name.endswith("/dependencies.json"):
            content = [{"name": "synthetic-pkg", "version": "1.0"}]
        if name.endswith("/sandbox-image.json"):
            content = {
                "requested_image": "python:3.13-slim-bookworm@sha256:" + "d" * 64,
                "image_id": "sha256:" + "e" * 64,
                "repo_digests": ["python@sha256:" + "d" * 64],
            }
        if name.endswith("/sandbox-integration.xml"):
            path.write_text(
                '<testsuite tests="1" failures="0" errors="0" skipped="0">'
                '<testcase name="test_real_docker_when_operator_supplies_local_image"/>'
                '</testsuite>', encoding="utf-8",
            )
        elif name.endswith(".xml"):
            path.write_text('<testsuites><testsuite tests="4" failures="0" errors="0" skipped="1"/></testsuites>', encoding="utf-8")
        else:
            path.write_text(json.dumps(content), encoding="utf-8")

    candidate = tmp_path / f"cli-agent-distributions-{sha}"
    package = tmp_path / f"cli-agent-package-{sha}"
    for name in ("test.whl", "test.tar.gz"):
        (candidate / name).write_bytes(b"synthetic " + name.encode())
    identity = artifacts.distribution_identity(candidate, commit=sha, lockfile=lockfile)
    artifacts.write_json(candidate / artifacts.IDENTITY_FILE, identity)
    for path in candidate.iterdir():
        shutil.copyfile(path, package / path.name)
    (package / artifacts.CHECKSUM_FILE).unlink()
    artifacts.write_package_checksums(package, commit=sha, lockfile=lockfile)

    for platform in ("ubuntu-latest", "windows-latest"):
        directory = tmp_path / f"wheel-trust-contracts-{platform}-{sha}"
        record = artifacts.contract_identity(
            identity, directory, platform=platform, artifact_id="123",
        )
        artifacts.write_json(directory / artifacts.CONTRACT_FILE, record)
    assert report()["complete"]
    return report, needs, sha, candidate, package


def test_evidence_report_never_marks_missing_or_failed_jobs_complete(tmp_path, monkeypatch, evidence_fixture):
    build_report, needs, sha, _, _ = evidence_fixture
    report = build_report()
    assert report["complete"] and report["bandit_unresolved_findings"] == 0
    assert all(len(entry["sha256"]) == 64 for entry in report["artifacts"])
    assert report["summaries"]["adversarial"]["ubuntu-latest"]["tests"] == 4
    assert report["summaries"]["optimized_security"]["windows-latest"]["tests"] == 4
    bandit = tmp_path / f"static-security-{sha}/bandit.json"
    bandit.write_text(json.dumps({"errors": [], "results": [{"test_id": "B101"}]}), encoding="utf-8")
    unresolved = build_report()
    assert not unresolved["complete"] and unresolved["bandit_unresolved_findings"] == 1
    bandit.write_text(json.dumps({"errors": [], "results": []}), encoding="utf-8")
    junit = tmp_path / f"adversarial-security-ubuntu-latest-{sha}/adversarial.xml"
    junit.write_text("<invalid/>", encoding="utf-8")
    invalid = build_report()
    assert not invalid["complete"] and invalid["invalid_or_failed_evidence"]
    junit.write_text('<testsuite tests="1" failures="0" errors="0" skipped="0"/>', encoding="utf-8")
    needs["secret-security"]["result"] = "failure"
    assert not build_report()["complete"]
    needs["secret-security"]["result"] = "success"
    needs["compatibility-test"]["result"] = "skipped"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/feature/example")
    assert not build_report()["complete"]
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    assert not build_report()["complete"]
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    assert not build_report()["complete"]
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v1.1.0")
    assert not build_report()["complete"]
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/42/merge")
    assert not build_report()["complete"]



@pytest.mark.parametrize("reason", [
    "missing-python-profile", "missing-package", "wrong-version", "extra-package",
    "duplicate", "duplicate-name-different-version", "skipped", "malformed-inventory",
    "malformed-vulns", "finding",
])
def test_dependency_evidence_requires_exact_clean_inventory(tmp_path, evidence_fixture, reason):
    report, _, sha, _, _ = evidence_fixture
    result = report()
    assert result["complete"]
    assert len(result["summaries"]["dependency_audit"]) == 24
    directory = tmp_path / f"dependency-audit-windows-latest-py3.14-web-{sha}"
    inventory = directory / "dependencies.json"
    scan = directory / "pip-audit.json"
    data = json.loads(scan.read_text(encoding="utf-8"))
    item = data["dependencies"][0]
    if reason == "missing-python-profile":
        shutil.rmtree(directory)
    elif reason == "missing-package":
        inventory.write_text(json.dumps([
            {"name": "synthetic-pkg", "version": "1.0"},
            {"name": "another", "version": "2.0"},
        ]), encoding="utf-8")
    elif reason == "wrong-version":
        item["version"] = "2.0"
    elif reason == "extra-package":
        data["dependencies"].append({"name": "extra", "version": "1.0", "vulns": []})
    elif reason == "duplicate":
        data["dependencies"].append(dict(item))
    elif reason == "duplicate-name-different-version":
        data["dependencies"].append({**item, "version": "2.0"})
        inventory.write_text(json.dumps([
            {"name": "synthetic-pkg", "version": "1.0"},
            {"name": "synthetic_pkg", "version": "2.0"},
        ]), encoding="utf-8")
    elif reason == "skipped":
        item["skip_reason"] = "unavailable"
    elif reason == "malformed-inventory":
        inventory.write_text("{}", encoding="utf-8")
    elif reason == "malformed-vulns":
        item["vulns"] = [{"id": ""}]
    elif reason == "finding":
        item["vulns"] = [{"id": "test-advisory"}]
    if scan.exists():
        scan.write_text(json.dumps(data), encoding="utf-8")
    rejected = report()
    assert not rejected["complete"]
    assert rejected["missing"] or rejected["invalid_or_failed_evidence"]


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


@pytest.mark.parametrize("reason", [
    "missing-contract", "missing-junit", "missing-runtime", "failed-junit", "all-skipped",
    "wrong-platform", "wrong-build-id", "empty-inventory", "edited-inventory",
    "wrong-wheel-digest", "changed-build", "changed-package",
    "different-valid-package", "extra-wheel", "missing-sdist",
    "bad-checksums", "changed-lockfile", "missing-build-id", "missing-package-id",
    "same-artifact-id", "failed-contract-job", "skipped-build-job",
])
def test_release_gate_rejects_incomplete_or_different_wheel(
    tmp_path, evidence_fixture, reason,
):
    import release_artifacts as artifacts

    report, needs, sha, candidate, package = evidence_fixture
    directory = tmp_path / f"wheel-trust-contracts-windows-latest-{sha}"
    record_file = directory / artifacts.CONTRACT_FILE
    record = json.loads(record_file.read_text(encoding="utf-8"))
    lockfile = tmp_path / "uv.lock"
    overrides = {}
    if reason == "missing-contract":
        record_file.unlink()
    elif reason == "missing-junit":
        (directory / artifacts.JUNIT_FILE).unlink()
    elif reason == "missing-runtime":
        (directory / artifacts.RUNTIME_FILE).unlink()
    elif reason in {"failed-junit", "all-skipped"}:
        # Even a record with a matching XML hash cannot excuse failed tests.
        xml = '<testsuite tests="4" failures="1" errors="0" skipped="0"/>' if reason == "failed-junit" else '<testsuite tests="4" failures="0" errors="0" skipped="4"/>'
        (directory / artifacts.JUNIT_FILE).write_text(xml, encoding="utf-8")
        record["junit_sha256"] = artifacts.sha256(directory / artifacts.JUNIT_FILE)
        artifacts.write_json(record_file, record)
    elif reason == "wrong-platform":
        record["platform"] = "ubuntu-latest"
        artifacts.write_json(record_file, record)
    elif reason == "wrong-build-id":
        record["build_artifact_id"] = "999"
        artifacts.write_json(record_file, record)
    elif reason in {"empty-inventory", "edited-inventory"}:
        (directory / artifacts.INVENTORY_FILE).write_text(
            "" if reason == "empty-inventory" else "new package", encoding="utf-8",
        )
    elif reason == "wrong-wheel-digest":
        record["distribution"]["wheel"]["sha256"] = "f" * 64
        artifacts.write_json(record_file, record)
    elif reason == "changed-build":
        (candidate / "test.whl").write_bytes(b"changed")
    elif reason == "changed-package":
        (package / "test.whl").write_bytes(b"changed")
    elif reason == "different-valid-package":
        # A self-consistent package with freshly generated checksums still
        # cannot pass unless it is the very same wheel/sdist as the build.
        (package / "test.whl").write_bytes(b"valid but different")
        identity = artifacts.distribution_identity(package, commit=sha, lockfile=lockfile)
        artifacts.write_json(package / artifacts.IDENTITY_FILE, identity)
        (package / artifacts.CHECKSUM_FILE).unlink()
        artifacts.write_package_checksums(package, commit=sha, lockfile=lockfile)
    elif reason == "extra-wheel":
        (package / "extra.whl").write_bytes(b"extra")
    elif reason == "missing-sdist":
        (package / "test.tar.gz").unlink()
    elif reason == "bad-checksums":
        (package / artifacts.CHECKSUM_FILE).write_text("wrong\n", encoding="utf-8")
    elif reason == "changed-lockfile":
        lockfile.write_text("modified lockfile", encoding="utf-8")
    elif reason == "missing-build-id":
        overrides["build_artifact_id"] = ""
    elif reason == "missing-package-id":
        overrides["package_artifact_id"] = ""
    elif reason == "same-artifact-id":
        overrides["package_artifact_id"] = "123"
    elif reason == "failed-contract-job":
        needs["wheel-trust-contracts"]["result"] = "failure"
    elif reason == "skipped-build-job":
        needs["build-distributions"]["result"] = "skipped"
    assert not report(**overrides)["complete"]


def test_cli_only_exports_approved_artifact_id_after_full_verification(tmp_path, evidence_fixture):
    import os
    import subprocess
    import sys

    _, needs, sha, _, package = evidence_fixture
    script = Path(__file__).resolve().parents[1] / "scripts" / "security_evidence_report.py"
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.1.0"\n', encoding="utf-8")
    output = tmp_path / "github-output.txt"
    env = {
        **os.environ,
        "GITHUB_SHA": sha,
        "AUDIT_JOB_RESULTS": json.dumps(needs),
        "BUILD_ARTIFACT_ID": "123",
        "PACKAGE_ARTIFACT_ID": "456",
        "GITHUB_OUTPUT": str(output),
    }
    command = [sys.executable, str(script), str(tmp_path)]
    valid = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True)
    assert valid.returncode == 0, valid.stderr
    import release_artifacts as artifacts
    expected = artifacts.sha256(package / artifacts.CHECKSUM_FILE)
    assert output.read_text(encoding="utf-8") == (
        f"package-artifact-id=456\npackage-checksums-sha256={expected}\n"
    )
    output.unlink()
    inventory = tmp_path / f"dependency-audit-ubuntu-latest-py3.13-core-{sha}/dependencies.json"
    original = inventory.read_bytes()
    inventory.write_text('[{"name":"synthetic-pkg","version":"2.0"}]', encoding="utf-8")
    invalid = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True)
    assert invalid.returncode != 0
    assert not output.exists()
    inventory.write_bytes(original)
    (package / "test.whl").write_bytes(b"tampered wheel")
    invalid = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True)
    assert invalid.returncode != 0
    assert not output.exists()
    assert not json.loads((tmp_path / "security-evidence.json").read_text(encoding="utf-8"))["complete"]


def test_privileged_jobs_recheck_approved_bytes_even_after_download(tmp_path, evidence_fixture):
    import os
    import subprocess
    import yaml
    import release_artifacts as artifacts

    if os.name != "posix" or not shutil.which("sha256sum") or not shutil.which("bash"):
        pytest.skip("Linux checksum gate executes only on Ubuntu privileged jobs")
    _, _, _, _, package = evidence_fixture
    approved = artifacts.sha256(package / artifacts.CHECKSUM_FILE)
    downloaded = tmp_path / "package"
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml"
    jobs = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    for name in ("provenance", "publish"):
        shutil.copytree(package, downloaded)
        run = next(
            step["run"] for step in jobs[name]["steps"]
            if step.get("name") == "Verify the exact approved package bytes"
        )
        env = {**os.environ, "APPROVED_CHECKSUMS_SHA256": approved}
        def verify():
            return subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", run],
                cwd=tmp_path, env=env, capture_output=True, text=True,
            ).returncode
        assert verify() == 0
        (downloaded / "extra.whl").write_bytes(b"not approved")
        assert verify() != 0
        (downloaded / "extra.whl").unlink()
        (downloaded / "test.whl").write_bytes(b"corrupted")
        assert verify() != 0
        # The checksum file itself is separately bound to the evidence gate.
        (downloaded / artifacts.CHECKSUM_FILE).write_text(
            (downloaded / artifacts.CHECKSUM_FILE).read_text(encoding="utf-8").replace(
                artifacts.sha256(package / "test.whl"), artifacts.sha256(downloaded / "test.whl")
            ), encoding="utf-8",
        )
        assert verify() != 0
        shutil.rmtree(downloaded)


def test_release_evidence_requires_actual_docker_and_recorded_image(tmp_path, evidence_fixture):
    report, needs, sha, _, _ = evidence_fixture
    directory = tmp_path / f"sandbox-integration-{sha}"
    result = directory / "sandbox-integration.xml"
    image = directory / "sandbox-image.json"
    assert report()["complete"]
    needs["sandbox-integration"]["result"] = "skipped"
    assert not report()["complete"]
    needs["sandbox-integration"]["result"] = "success"
    original = result.read_text(encoding="utf-8")
    result.write_text(
        '<testsuite tests="2" failures="0" errors="0" skipped="1">'
        '<testcase name="ordinary_unit_test"/>'
        '<testcase name="test_real_docker_when_operator_supplies_local_image"><skipped/></testcase>'
        '</testsuite>', encoding="utf-8",
    )
    assert not report()["complete"]
    result.write_text(original, encoding="utf-8")
    value = json.loads(image.read_text(encoding="utf-8"))
    value["repo_digests"] = ["python@sha256:" + "f" * 64]
    image.write_text(json.dumps(value), encoding="utf-8")
    assert not report()["complete"]
    image.unlink()
    assert not report()["complete"]
