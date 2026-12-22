"""Contract checks for the same-build release job DAG and package examples."""
from pathlib import Path
import tomllib

import yaml


ROOT = Path(__file__).resolve().parents[1]


def _jobs():
    return yaml.load(
        (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )["jobs"]


def _steps_with(job, action):
    return [step for step in job["steps"] if step.get("uses", "").startswith(action + "@")]


def _needs(job):
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def test_one_build_and_both_platforms_test_the_same_artifact():
    jobs = _jobs()
    builds = [
        name for name, job in jobs.items()
        for step in job.get("steps", []) if "uv build " in step.get("run", "")
    ]
    assert builds == ["build-distributions"]
    build = jobs["build-distributions"]
    assert "if" not in build
    assert build["outputs"]["artifact-id"] == "${{ steps.upload.outputs.artifact-id }}"
    wheel_contracts = jobs["wheel-trust-contracts"]
    assert set(wheel_contracts["strategy"]["matrix"]["os"]) == {"ubuntu-latest", "windows-latest"}
    assert "build-distributions" in _needs(wheel_contracts)
    assert "if" not in wheel_contracts
    for name in ("wheel-trust-contracts", "package"):
        downloads = _steps_with(jobs[name], "actions/download-artifact")
        assert len(downloads) == 1
        assert downloads[0]["with"]["artifact-ids"] == "${{ needs.build-distributions.outputs.artifact-id }}"
        assert downloads[0]["with"]["merge-multiple"] == "true"
    commands = "\n".join(step.get("run", "") for step in wheel_contracts["steps"])
    assert commands.index("verify-build") < commands.index("uv pip install") < commands.index("pytest") < commands.index("record-contract")
    assert "uv sync --frozen" in commands and "--no-install-project" in commands
    assert "continue-on-error" not in wheel_contracts
    assert all("continue-on-error" not in step for step in wheel_contracts["steps"])


def test_only_evidence_approved_immutable_package_can_be_attested_or_published():
    jobs = _jobs()
    evidence = jobs["security-evidence"]
    for name in ("security-evidence", "provenance", "publish"):
        assert {"build-distributions", "wheel-trust-contracts", "package"} <= _needs(jobs[name])
    assert evidence["outputs"]["package-artifact-id"] == "${{ steps.report.outputs.package-artifact-id }}"
    assert evidence["outputs"]["package-checksums-sha256"] == "${{ steps.report.outputs.package-checksums-sha256 }}"
    downloads = _steps_with(evidence, "actions/download-artifact")
    ids = {step["with"].get("artifact-ids") for step in downloads}
    assert "${{ needs.build-distributions.outputs.artifact-id }}" in ids
    assert "${{ needs.package.outputs.artifact-id }}" in ids
    for name in ("provenance", "publish"):
        assert "security-evidence" in _needs(jobs[name])
        for step in _steps_with(jobs[name], "actions/download-artifact"):
            assert step["with"]["artifact-ids"] == "${{ needs.security-evidence.outputs.package-artifact-id }}"
            assert step["with"]["merge-multiple"] == "true"
        assert "needs.security-evidence.outputs.package-artifact-id != ''" in jobs[name]["if"]
        assert "needs.security-evidence.outputs.package-checksums-sha256 != ''" in jobs[name]["if"]
        verification = next(step for step in jobs[name]["steps"] if step.get("name") == "Verify the exact approved package bytes")
        assert verification["env"]["APPROVED_CHECKSUMS_SHA256"] == "${{ needs.security-evidence.outputs.package-checksums-sha256 }}"
        assert "sha256sum --strict --check -" in verification["run"]
        assert "sha256sum --strict --check SHA256SUMS.txt" in verification["run"]
        assert jobs[name]["steps"].index(verification) < len(jobs[name]["steps"]) - 1
    assert "provenance" in _needs(jobs["publish"])
    assert jobs["publish"]["environment"] == "package-publish"
    assert jobs["publish"]["if"].find("refs/tags/v") >= 0


def test_example_rag_install_uses_published_distribution_name():
    project_name = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["name"]
    example = (ROOT / "src/cli_agent/settings/config.example.toml").read_text(encoding="utf-8")
    assert f"pip install '{project_name}[rag]'" in example
    assert "pip install 'cli-agent[rag]'" not in example


def test_lockfile_hash_is_platform_independent():
    assert "/uv.lock text eol=lf" in (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert b"\r\n" not in (ROOT / "uv.lock").read_bytes()


def test_docker_integration_is_selective_for_sub_prs_and_required_for_full_release():
    workflow = yaml.load(
        (ROOT / ".github/workflows/sandbox-integration.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    assert "workflow_call" in workflow["on"]
    assert "push" not in workflow["on"]
    pr = workflow["on"]["pull_request"]
    assert pr["branches-ignore"] == ["main"]
    assert {"src/cli_agent/sandbox/**", "src/cli_agent/native/sandbox.py",
            "src/cli_agent/security/filesystem_security.py",
            "tests/test_sandbox_tools.py", "uv.lock"} <= set(pr["paths"])
    jobs = _jobs()
    assert jobs["sandbox-integration"]["uses"] == "./.github/workflows/sandbox-integration.yml"
    assert jobs["sandbox-integration"]["if"] == (
        "${{ github.event_name != 'pull_request' || github.base_ref == 'main' }}"
    )
    assert "sandbox-integration" in _needs(jobs["security-evidence"])
    assert "security-evidence" in _needs(jobs["publish"])
    assert "@sha256:" in workflow["jobs"]["docker"]["env"]["SANDBOX_TEST_IMAGE_REF"]
    assert all("continue-on-error" not in step for step in workflow["jobs"]["docker"]["steps"])
    assert all("uv build " not in step.get("run", "") for step in workflow["jobs"]["docker"]["steps"])

def test_dependency_audit_covers_full_release_python_matrix_and_validates_profiles():
    jobs = _jobs()
    audit = jobs["dependency-audit"]
    matrix = audit["strategy"]["matrix"]
    assert set(matrix["os"]) == {"ubuntu-latest", "windows-latest"}
    assert set(matrix["profile"]) == {"core", "web", "telemetry"}
    assert matrix["python-version"] == (
        "${{ fromJSON((github.event_name != 'pull_request' || github.base_ref == 'main') "
        "&& '[\"3.11\",\"3.12\",\"3.13\",\"3.14\"]' || '[\"3.11\"]') }}"
    )
    setup = _steps_with(audit, "actions/setup-python")[0]
    assert setup["with"]["python-version"] == "${{ matrix.python-version }}"
    steps = "\n".join(step.get("run", "") for step in audit["steps"])
    assert 'uv sync --python "$AUDIT_PYTHON" --frozen' in steps
    assert "pip-audit --strict" in steps and "--require-clean" in steps
    upload = _steps_with(audit, "actions/upload-artifact")[0]
    assert upload["with"]["name"] == (
        "dependency-audit-${{ matrix.os }}-py${{ matrix.python-version }}-${{ matrix.profile }}-${{ github.sha }}"
    )
    assert "dependency-audit" in _needs(jobs["security-evidence"])
