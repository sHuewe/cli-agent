"""Validate exact installed dependency coverage for required and advisory audits."""
from __future__ import annotations

import argparse
import json
import os
import re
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


def validate_scan(inventory: Any, report: Any) -> dict[str, int]:
    if not isinstance(inventory, list) or not inventory:
        raise ValueError("Missing dependency inventory")
    expected = {_package_key(item) for item in inventory}
    if len({name for name, _ in expected}) != len(inventory):
        raise ValueError("Duplicate inventory entries")
    if not isinstance(report, dict) or not isinstance(report.get("dependencies"), list):
        raise ValueError("Missing audit dependency results")
    seen: set[tuple[str, str]] = set()
    seen_names: set[str] = set()
    findings: dict[str, int] = {}
    for item in report["dependencies"]:
        if not isinstance(item, dict) or "skip_reason" in item:
            raise ValueError("Scanner skipped or returned an invalid package")
        key = _package_key(item)
        if key[0] in seen_names:
            raise ValueError("Duplicate audit results")
        seen.add(key)
        seen_names.add(key[0])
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
    return findings


def validate_report(inventory: Any, report: Any, status: int) -> dict[str, int]:
    if status not in (0, 1):
        raise ValueError("Unexpected scanner exit status")
    findings = validate_scan(inventory, report)
    if status != int(bool(findings)):
        raise ValueError("Scanner exit status does not match the audit results")
    return findings


OPTIONAL_PROFILES = {"rag": "chromadb", "lance": "lancedb"}


def validate_optional_inventory(inventory: Any, profile: str) -> None:
    """Reject a complete scan of the wrong environment (e.g. omitted extra)."""
    if OPTIONAL_PROFILES[profile] not in {_package_key(item)[0] for item in inventory}:
        raise ValueError(f"Expected dependency {OPTIONAL_PROFILES[profile]!r} is missing from profile {profile!r}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("status", type=int)
    parser.add_argument("--require-clean", action="store_true")
    parser.add_argument("--profile", choices=OPTIONAL_PROFILES)
    args = parser.parse_args()
    if args.require_clean == (args.profile is not None):
        parser.error("Choose --require-clean for a gated audit or --profile for an optional audit.")
    try:
        inventory = json.loads(args.inventory.read_text(encoding="utf-8-sig"))
        report = json.loads(args.report.read_text(encoding="utf-8-sig"))
        findings = validate_report(inventory, report, args.status)
        if args.profile is not None:
            validate_optional_inventory(inventory, args.profile)
        if args.require_clean and findings:
            raise ValueError("Required dependency audit has unresolved findings")
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Dependency audit failed: {exc}") from exc
    if args.require_clean:
        print(f"Required dependency audit: complete clean scan of {len(inventory)} packages.")
        return
    label = f"Optional RAG audit ({args.profile})"
    total = sum(findings.values())
    if total:
        print(f"::warning title={label}::{total} findings in {len(findings)} packages. Outside core baseline; not approved or waived.")
    else:
        print(f"{label}: no known vulnerabilities reported.")
    lines = [
        f"## {label}",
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
