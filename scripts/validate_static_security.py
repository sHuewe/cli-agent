"""Validate Bandit completion; retain findings, not source snippets."""
import json
import sys
from pathlib import Path


def validate(report: dict, status: int) -> dict:
    if status not in (0, 1) or not isinstance(report, dict):
        raise ValueError("Bandit did not complete successfully.")
    findings = report.get("results")
    if report.get("errors") != [] or not isinstance(findings, list):
        raise ValueError("Bandit scan was incomplete.")
    if bool(findings) != (status == 1):
        raise ValueError("Bandit exit status does not match findings.")
    metrics = report.get("metrics", {})
    if not isinstance(metrics, dict) or metrics.get("_totals", {}).get("loc", 0) <= 0:
        raise ValueError("Bandit did not scan source.")
    for finding in findings:
        if not isinstance(finding, dict):
            raise ValueError("Invalid Bandit result.")
        finding.pop("code", None)
    return report


if __name__ == "__main__":
    source, target, status = sys.argv[1:]
    report = validate(json.loads(Path(source).read_text(encoding="utf-8")), int(status))
    Path(target).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if report["results"]:
        print(f'::warning::Bandit reports {len(report["results"])} advisory findings; triage required.')
