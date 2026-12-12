"""Assemble same-run audit artifacts and explicitly report absent evidence."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tomllib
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
    manifest = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            manifest.append({"path": path.relative_to(root).as_posix(), "sha256": digest,
                             "bytes": path.stat().st_size})
    bandit_file = root / f"static-security-{sha}/bandit.json"
    bandit_findings = None
    if bandit_file.is_file():
        bandit_findings = len(json.loads(bandit_file.read_text(encoding="utf-8"))["results"])
    return {
        "schema": "cli-agent.security-evidence.v1",
        "commit": sha,
        "version": version,
        "workflow_run": os.environ.get("GITHUB_RUN_ID"),
        "workflow_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "event": os.environ.get("GITHUB_EVENT_NAME"),
        "jobs": jobs,
        "missing": missing,
        "bandit_advisory_findings": bandit_findings,
        "complete": not missing and all(value == "success" for value in jobs.values()),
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
        f"Bandit advisory findings: {report['bandit_advisory_findings']} (null = unavailable; findings require triage).",
        "", "## Missing evidence", "",
        *([f"- {path}" for path in report["missing"]] or ["None."]), "",
        "## Scope and limitations", "",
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
