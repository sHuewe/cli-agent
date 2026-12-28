"""Assemble same-run audit artifacts and explicitly report absent evidence."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

from check_optional_dependency_audit import validate_scan
from release_artifacts import (
    CHECKSUM_FILE, CONTRACT_FILE, IDENTITY_FILE, INVENTORY_FILE, JUNIT_FILE, RUNTIME_FILE,
    verify_artifact_id, verify_candidate, verify_contract, verify_package,
)

AUDIT_PYTHON_VERSIONS = ("3.11", "3.12", "3.13", "3.14")
AUDIT_PROFILES = ("core", "web", "telemetry")


def dependency_audit_directory(os_name: str, python_version: str, profile: str, sha: str) -> str:
    return f"dependency-audit-{os_name}-py{python_version}-{profile}-{sha}"


REQUIRED_JOBS = (
    "test", "compatibility-test", "coverage-summary", "dependency-audit",
    "adversarial-security", "static-security", "secret-security",
    "build-distributions", "wheel-trust-contracts", "package", "sandbox-integration",
)


def expected_files(sha: str) -> list[str]:
    paths = [
        f"audit-coverage-combined-{sha}/coverage.json",
        f"audit-coverage-combined-{sha}/security-coverage.md",
        f"static-security-{sha}/bandit.json",
        f"sandbox-integration-{sha}/sandbox-integration.xml",
        f"sandbox-integration-{sha}/sandbox-image.json",
        f"cli-agent-distributions-{sha}/{IDENTITY_FILE}",
        f"cli-agent-package-{sha}/{IDENTITY_FILE}",
        f"cli-agent-package-{sha}/{CHECKSUM_FILE}",
        f"cli-agent-package-{sha}/cli-agent-python311-windows.cdx.json",
    ]
    for os_name in ("ubuntu-latest", "windows-latest"):
        paths += [
            f"audit-coverage-{os_name}-{sha}/coverage.json",
            f"adversarial-security-{os_name}-{sha}/adversarial.xml",
            f"adversarial-security-{os_name}-{sha}/optimized.xml",
            f"wheel-trust-contracts-{os_name}-{sha}/{CONTRACT_FILE}",
            f"wheel-trust-contracts-{os_name}-{sha}/{JUNIT_FILE}",
            f"wheel-trust-contracts-{os_name}-{sha}/{INVENTORY_FILE}",
            f"wheel-trust-contracts-{os_name}-{sha}/{RUNTIME_FILE}",
        ]
        for python_version in AUDIT_PYTHON_VERSIONS:
            for profile in AUDIT_PROFILES:
                directory = dependency_audit_directory(os_name, python_version, profile, sha)
                paths += [f"{directory}/pip-audit.json", f"{directory}/dependencies.json"]
    return paths


def build_report(
    root: Path, sha: str, needs: dict, version: str, *,
    lockfile: Path, build_artifact_id: str, package_artifact_id: str,
) -> dict:
    missing = [path for path in expected_files(sha) if not (root / path).is_file()]
    candidate = root / f"cli-agent-distributions-{sha}"
    package = root / f"cli-agent-package-{sha}"
    for directory in (candidate, package):
        for pattern in ("*.whl", "*.tar.gz"):
            if not any(path.is_file() for path in directory.glob(pattern)):
                missing.append(f"{directory.name}/{pattern}")
    jobs = {name: needs.get(name, {}).get("result", "unknown") for name in REQUIRED_JOBS}
    # This report is generated only for full audit runs. A skipped job
    # never counts as complete evidence, including manual branch audits.
    manifest = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            manifest.append({"path": path.relative_to(root).as_posix(), "sha256": digest,
                             "bytes": path.stat().st_size})
    invalid = []
    summaries = {}

    def read(path, extract):
        file = root / path
        if not file.is_file():
            return None
        try:
            return extract(file)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, ET.ParseError):
            invalid.append(path)
            return None

    def coverage(path):
        totals = json.loads(path.read_text(encoding="utf-8"))["totals"]
        return {key: totals[key] for key in ("num_statements", "covered_lines",
                "num_branches", "covered_branches", "percent_covered")}

    def junit(path):
        document = ET.parse(path).getroot()
        suites = [document] if document.tag == "testsuite" else document.findall("testsuite")
        if not suites:
            raise ValueError("Missing testsuites")
        result = {key: sum(int(suite.attrib.get(key, "0")) for suite in suites)
                  for key in ("tests", "failures", "errors", "skipped")}
        if (result["tests"] <= result["skipped"] or result["skipped"] < 0
                or result["failures"] or result["errors"]):
            raise ValueError("Required security regression tests did not pass")
        return result

    def sandbox_junit(path):
        result = junit(path)
        matches = ET.parse(path).findall(
            './/testcase[@name="test_real_docker_when_operator_supplies_local_image"]'
        )
        if len(matches) != 1 or any(
            matches[0].find(tag) is not None for tag in ("failure", "error", "skipped")
        ):
            raise ValueError("Actual Docker integration test did not pass")
        return result

    def sandbox_image(path):
        value = json.loads(path.read_text(encoding="utf-8"))
        digest = value["requested_image"].rsplit("@", 1)[-1]
        pattern = r"sha256:[0-9a-f]{64}"
        if (
            "@" not in value["requested_image"]
            or not re.fullmatch(pattern, digest)
            or not re.fullmatch(pattern, value["image_id"])
            or not isinstance(value["repo_digests"], list)
            or not any(ref.endswith("@" + digest) for ref in value["repo_digests"])
        ):
            raise ValueError("Missing or inconsistent test image digest")
        return value

    def dependencies(path):
        inventory = json.loads(path.with_name("dependencies.json").read_text(encoding="utf-8-sig"))
        report = json.loads(path.read_text(encoding="utf-8-sig"))
        findings = validate_scan(inventory, report)
        return {"packages": len(inventory), "vulnerabilities": sum(findings.values())}

    def bandit(path):
        report = json.loads(path.read_text(encoding="utf-8"))
        if report["errors"] or not isinstance(report["results"], list):
            raise ValueError("Incomplete static analysis")
        return len(report["results"])

    # Bind the original build, both successful installed-wheel contract
    # artifacts, and the final immutable package to the very same bytes.
    identity = None
    for name, artifact_id in (("build-distributions", build_artifact_id),
                              ("package", package_artifact_id)):
        try:
            verify_artifact_id(artifact_id)
        except ValueError:
            invalid.append(f"{name}: missing or invalid artifact ID")
    if build_artifact_id == package_artifact_id:
        invalid.append("Build and final package artifact IDs must be distinct")
    try:
        identity = verify_candidate(candidate, commit=sha, lockfile=lockfile)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        invalid.append(f"{candidate.name}: {exc}")
    if identity is not None:
        try:
            verify_package(package, commit=sha, lockfile=lockfile, candidate=identity)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            invalid.append(f"{package.name}: {exc}")

    summaries["distribution_identity"] = identity
    summaries["wheel_contracts"] = {}
    summaries["combined_coverage"] = read(f"audit-coverage-combined-{sha}/coverage.json", coverage)
    summaries["sandbox_integration"] = {
        "tests": read(f"sandbox-integration-{sha}/sandbox-integration.xml", sandbox_junit),
        "image": read(f"sandbox-integration-{sha}/sandbox-image.json", sandbox_image),
    }
    summaries["adversarial"] = {}
    summaries["optimized_security"] = {}
    summaries["dependency_audit"] = {}
    for os_name in ("ubuntu-latest", "windows-latest"):
        directory = root / f"wheel-trust-contracts-{os_name}-{sha}"
        results = read(f"{directory.name}/{JUNIT_FILE}", junit)
        contract = None
        if identity is not None:
            try:
                contract = verify_contract(
                    directory, identity, platform=os_name, artifact_id=build_artifact_id,
                )
            except (OSError, ValueError, TypeError, KeyError) as exc:
                invalid.append(f"{directory.name}: {exc}")
        summaries["wheel_contracts"][os_name] = {"tests": results, "identity": contract}
        summaries["adversarial"][os_name] = read(
            f"adversarial-security-{os_name}-{sha}/adversarial.xml", junit)
        summaries["optimized_security"][os_name] = read(
            f"adversarial-security-{os_name}-{sha}/optimized.xml", junit)
        for python_version in AUDIT_PYTHON_VERSIONS:
            for profile in AUDIT_PROFILES:
                key = f"{os_name}/Python {python_version}/{profile}"
                directory = dependency_audit_directory(os_name, python_version, profile, sha)
                path = f"{directory}/pip-audit.json"
                summary = read(path, dependencies)
                summaries["dependency_audit"][key] = summary
                if summary is not None and summary["vulnerabilities"]:
                    invalid.append(path)
    bandit_path = f"static-security-{sha}/bandit.json"
    bandit_findings = read(bandit_path, bandit)
    if bandit_findings:
        invalid.append(bandit_path)
    return {
        "schema": "cli-agent.security-evidence.v1",
        "commit": sha,
        "version": version,
        "workflow_run": os.environ.get("GITHUB_RUN_ID"),
        "workflow_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "build_artifact_id": build_artifact_id,
        "package_artifact_id": package_artifact_id,
        "event": os.environ.get("GITHUB_EVENT_NAME"),
        "jobs": jobs,
        "missing": missing,
        "invalid_or_failed_evidence": invalid,
        "summaries": summaries,
        "bandit_unresolved_findings": bandit_findings,
        "complete": not missing and not invalid and all(value == "success" for value in jobs.values()),
        "artifacts": manifest,
    }


def render(report: dict) -> str:
    lines = [
        "# Security evidence", "",
        f"- Source revision: {report['commit']}",
        f"- Project version: {report['version']}",
        f"- Workflow run / attempt: {report['workflow_run']} / {report['workflow_attempt']}",
        f"- Trigger: {report['event']}",
        f"- Required automated evidence complete: {report['complete']}", "",
        "| Required job | Result |", "| --- | --- |",
        *[f"| {name} | {result} |" for name, result in report["jobs"].items()], "",
        f"Bandit unresolved findings: {report['bandit_unresolved_findings']} (null = unavailable; nonzero blocks the gate).",
        "", "## Missing evidence", "",
        *([f"- {path}" for path in report["missing"]] or ["None."]), "",
        "## Invalid or failed evidence", "",
        *([f"- {path}" for path in report["invalid_or_failed_evidence"]] or ["None."]), "",
        "## Verification summary", "",
        "Combined line/branch coverage: " + json.dumps(report["summaries"]["combined_coverage"]),
        "", f"Immutable build artifact ID: {report['build_artifact_id']}",
        f"Immutable release package artifact ID: {report['package_artifact_id']}",
        "Distribution identity (including SHA-256): " + json.dumps(report["summaries"]["distribution_identity"]),
        "", "| Platform | Installed-wheel trust contracts |", "| --- | --- |",
        *[f"| {name} | {json.dumps(value['tests'])} |" for name, value in report["summaries"]["wheel_contracts"].items()],
        "", "| Platform | Adversarial regression test results |", "| --- | --- |",
        *[f"| {name} | {json.dumps(value)} |" for name, value in report["summaries"]["adversarial"].items()],
        "", "| Platform | Optimized Python security tests |", "| --- | --- |",
        *[f"| {name} | {json.dumps(value)} |" for name, value in report["summaries"]["optimized_security"].items()],
        "", "| Profile | Dependency audit results |", "| --- | --- |",
        *[f"| {name} | {json.dumps(value)} |" for name, value in report["summaries"]["dependency_audit"].items()],
        "", "## Actual Docker integration", "",
        f"- Linux test and image evidence: {json.dumps(report['summaries']['sandbox_integration'])}",
        "", "## Scope and limitations", "",
        "- CI results for this revision, not an independent penetration test or deployment approval.",
        "- Core/web/telemetry locked profiles on Windows and Linux for Python 3.11–3.14; actual deployment inventories still require comparison. Optional ChromaDB and LanceDB extras are assessed independently in a separate advisory workflow; their findings are not waived.",
        "- Security tests simulate hostile model/tool behavior; they do not prove semantic immunity to prompt injection.",
        "- Secret scanning is detector-based, not proof of absence of credentials.",
        "- Actual Docker tests cover the recorded Linux image, not Windows/WSL Docker or a deployed remote sandbox executor.",
        "- See docs/security/security-controls.md, docs/architecture/data-flow.md, docs/security/security.md, docs/security/security-audit.md and SECURITY.md at this commit.",
        "- Review Bandit findings, residual risks, actual deployment inventory and independent assessment before accepting the release.",
        "- Signed package provenance is a separate main-branch job, not asserted by this report.",
        "", "## Artifact inventory (SHA-256 in security-evidence.json)", "",
        *[f"- {entry['path']}" for entry in report["artifacts"]], "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    report = build_report(
        Path(sys.argv[1]), os.environ["GITHUB_SHA"],
        json.loads(os.environ["AUDIT_JOB_RESULTS"]), version,
        lockfile=Path("uv.lock"),
        build_artifact_id=os.environ.get("BUILD_ARTIFACT_ID", ""),
        package_artifact_id=os.environ.get("PACKAGE_ARTIFACT_ID", ""),
    )
    Path("security-evidence.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    Path("security-evidence.md").write_text(render(report), encoding="utf-8")
    if not report["complete"]:
        raise SystemExit("Required evidence is incomplete; see the uploaded manifest.")

    # Downstream privileged jobs consume only this exact, verified artifact ID.
    if output := os.environ.get("GITHUB_OUTPUT"):
        checksum_path = f"cli-agent-package-{report['commit']}/{CHECKSUM_FILE}"
        checksum_digest = next(
            entry["sha256"] for entry in report["artifacts"] if entry["path"] == checksum_path
        )
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write(f"package-artifact-id={report['package_artifact_id']}\n")
            stream.write(f"package-checksums-sha256={checksum_digest}\n")
