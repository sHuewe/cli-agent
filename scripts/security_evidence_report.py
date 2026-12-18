"""Assemble same-run audit artifacts and explicitly report absent evidence."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

REQUIRED_JOBS = (
    "test", "compatibility-test", "coverage-summary", "dependency-audit",
    "adversarial-security", "static-security", "secret-security", "package",
)


def expected_files(sha: str) -> list[str]:
    paths = [
        f"audit-coverage-combined-{sha}/coverage.json",
        f"audit-coverage-combined-{sha}/security-coverage.md",
        f"static-security-{sha}/bandit.json",
        f"cli-agent-package-{sha}/SHA256SUMS.txt",
        f"cli-agent-package-{sha}/cli-agent-python311-windows.cdx.json",
    ]
    for os_name in ("ubuntu-latest", "windows-latest"):
        paths += [
            f"audit-coverage-{os_name}-{sha}/coverage.json",
            f"adversarial-security-{os_name}-{sha}/adversarial.xml",
            f"adversarial-security-{os_name}-{sha}/optimized.xml",
        ]
        for profile in ("core", "web", "telemetry"):
            paths += [
                f"dependency-audit-{os_name}-{profile}-{sha}/pip-audit.json",
                f"dependency-audit-{os_name}-{profile}-{sha}/dependencies.json",
            ]
    return paths


def build_report(root: Path, sha: str, needs: dict, version: str) -> dict:
    missing = [path for path in expected_files(sha) if not (root / path).is_file()]
    package = root / f"cli-agent-package-{sha}"
    for pattern in ("*.whl", "*.tar.gz"):
        if not any(path.is_file() for path in package.glob(pattern)):
            missing.append(f"{package.name}/{pattern}")
    jobs = {name: needs.get(name, {}).get("result", "unknown") for name in REQUIRED_JOBS}
    event, git_ref = os.environ.get("GITHUB_EVENT_NAME"), os.environ.get("GITHUB_REF")
    # Only non-main branch pushes/dispatches may omit the compatibility matrix.
    # PRs, main, and release tags must provide successful compatibility evidence.
    if (jobs["compatibility-test"] == "skipped" and event in {"push", "workflow_dispatch"}
            and git_ref and git_ref.startswith("refs/heads/") and git_ref != "refs/heads/main"):
        jobs["compatibility-test"] = "not_required_for_ref"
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
        if result["tests"] <= result["skipped"] or result["failures"] or result["errors"]:
            raise ValueError("Required security regression tests did not pass")
        return result

    def dependencies(path):
        report = json.loads(path.read_text(encoding="utf-8"))
        entries = report["dependencies"]
        if not isinstance(entries, list) or not entries:
            raise ValueError("Empty dependency report")
        return {"packages": len(entries),
                "vulnerabilities": sum(len(entry["vulns"]) for entry in entries)}

    def bandit(path):
        report = json.loads(path.read_text(encoding="utf-8"))
        if report["errors"] or not isinstance(report["results"], list):
            raise ValueError("Incomplete static analysis")
        return len(report["results"])

    summaries["combined_coverage"] = read(f"audit-coverage-combined-{sha}/coverage.json", coverage)
    summaries["adversarial"] = {}
    summaries["optimized_security"] = {}
    summaries["dependency_audit"] = {}
    for os_name in ("ubuntu-latest", "windows-latest"):
        summaries["adversarial"][os_name] = read(
            f"adversarial-security-{os_name}-{sha}/adversarial.xml", junit)
        summaries["optimized_security"][os_name] = read(
            f"adversarial-security-{os_name}-{sha}/optimized.xml", junit)
        for profile in ("core", "web", "telemetry"):
            key = f"{os_name}/{profile}"
            path = f"dependency-audit-{os_name}-{profile}-{sha}/pip-audit.json"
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
        "event": os.environ.get("GITHUB_EVENT_NAME"),
        "jobs": jobs,
        "missing": missing,
        "invalid_or_failed_evidence": invalid,
        "summaries": summaries,
        "bandit_unresolved_findings": bandit_findings,
        "complete": not missing and not invalid and all(value == "success" or (name == "compatibility-test" and value == "not_required_for_ref")
                                                   for name, value in jobs.items()),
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
        "", "| Platform | Adversarial regression test results |", "| --- | --- |",
        *[f"| {name} | {json.dumps(value)} |" for name, value in report["summaries"]["adversarial"].items()],
        "", "| Platform | Optimized Python security tests |", "| --- | --- |",
        *[f"| {name} | {json.dumps(value)} |" for name, value in report["summaries"]["optimized_security"].items()],
        "", "| Profile | Dependency audit results |", "| --- | --- |",
        *[f"| {name} | {json.dumps(value)} |" for name, value in report["summaries"]["dependency_audit"].items()],
        "", "## Scope and limitations", "",
        "- CI results for this revision, not an independent penetration test or deployment approval.",
        "- Core/web/telemetry locked reference profiles only. Optional Chroma RAG is assessed in a separate advisory workflow; its findings are not waived.",
        "- Security tests simulate hostile model/tool behavior; they do not prove semantic immunity to prompt injection.",
        "- Secret scanning is detector-based, not proof of absence of credentials.",
        "- See docs/security-controls.md, docs/data-flow.md, docs/security.md, docs/security-audit.md and SECURITY.md at this commit.",
        "- Review Bandit findings, residual risks, actual deployment inventory and independent assessment before accepting the release.",
        "- Signed package provenance is a separate main-branch job, not asserted by this report.",
        "", "## Artifact inventory (SHA-256 in security-evidence.json)", "",
        *[f"- {entry['path']}" for entry in report["artifacts"]], "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    report = build_report(Path(sys.argv[1]), os.environ["GITHUB_SHA"],
                          json.loads(os.environ["AUDIT_JOB_RESULTS"]), version)
    Path("security-evidence.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    Path("security-evidence.md").write_text(render(report), encoding="utf-8")
    if not report["complete"]:
        raise SystemExit("Required evidence is incomplete; see the uploaded manifest.")
