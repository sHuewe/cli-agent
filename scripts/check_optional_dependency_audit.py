"""Distinguish a complete advisory audit with findings from scanner failure."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any


def _package_key(item: Any) -> tuple[str, str]:
    if not isinstance(item, dict):
        raise ValueError("Invalid package entry")
    name, version = item.get("name"), item.get("version")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ValueError("Invalid package name")
    if not isinstance(version, str) or not version or any(c.isspace() for c in version):
        raise ValueError("Invalid package version")
    return re.sub(r"[-_.]+", "-", name).lower(), version


def validate_report(inventory: Any, report: Any, status: int) -> dict[str, int]:
    if status not in (0, 1):
        raise ValueError("Unexpected scanner exit status")
    if not isinstance(inventory, list) or not inventory:
        raise ValueError("Missing dependency inventory")
    expected = {_package_key(item) for item in inventory}
    if len(expected) != len(inventory):
        raise ValueError("Duplicate inventory entries")
    if not isinstance(report, dict) or not isinstance(report.get("dependencies"), list):
        raise ValueError("Missing audit dependency results")
    seen: set[tuple[str, str]] = set()
    findings: dict[str, int] = {}
    for item in report["dependencies"]:
        if not isinstance(item, dict) or "skip_reason" in item:
            raise ValueError("Scanner skipped or returned an invalid package")
        key = _package_key(item)
        if key in seen:
            raise ValueError("Duplicate audit results")
        seen.add(key)
        vulns = item.get("vulns")
        if not isinstance(vulns, list) or any(
            not isinstance(v, dict) or not isinstance(v.get("id"), str) or not v["id"]
            for v in vulns
        ):
            raise ValueError("Invalid vulnerability results")
        if vulns:
            findings[key[0]] = findings.get(key[0], 0) + len(vulns)
    if seen != expected:
        raise ValueError("Audit does not cover the exact installed dependency inventory")
    if status != int(bool(findings)):
        raise ValueError("Scanner exit status does not match the audit results")
    return findings


def main() -> None:
    try:
        inventory = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8-sig"))
        report = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8-sig"))
        findings = validate_report(inventory, report, int(sys.argv[3]))
    except (OSError, ValueError, IndexError) as exc:
        raise SystemExit(f"Optional dependency audit failed: {exc}") from exc
    total = sum(findings.values())
    if total:
        print(f"::warning title=Optional Chroma RAG audit::{total} findings in {len(findings)} packages. Outside core baseline; not approved or waived.")
    else:
        print("Optional Chroma RAG audit: no known vulnerabilities reported.")
    lines = [
        "## Optional Chroma RAG dependency audit",
        f"Complete scan: {len(inventory)} packages, {total} findings.",
        "",
        "**Advisory only. This integration is outside the core security baseline.**",
        "A successful check means the scan completed; it does not approve the extra.",
        "",
    ]
    if findings:
        lines.extend(["| Package | Findings |", "| --- | ---: |"])
        lines.extend(f"| {name} | {count} |" for name, count in sorted(findings.items()))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
