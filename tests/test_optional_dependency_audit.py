"""Validate advisory status without hiding incomplete scanner results."""
import runpy
from pathlib import Path

import pytest

validate_report = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts" / "check_optional_dependency_audit.py")
)["validate_report"]

INVENTORY = [{"name": "Chroma_DB", "version": "1.0"}]


def report(vulns):
    return {"dependencies": [{"name": "chroma-db", "version": "1.0", "vulns": vulns}]}


def test_complete_advisory_scan_with_findings():
    assert validate_report(INVENTORY, report([{"id": "CVE-test"}]), 1) == {"chroma-db": 1}


def test_complete_clean_scan():
    assert validate_report(INVENTORY, report([]), 0) == {}


@pytest.mark.parametrize("data,status", [
    ({}, 1),
    ({"dependencies": []}, 0),
    ({"dependencies": [{"name": "chroma-db", "skip_reason": "unavailable"}]}, 1),
    ({"dependencies": [{"name": "chroma-db", "version": "2.0", "vulns": []}]}, 0),
    (report([]), 1),
    (report([{"id": "CVE-test"}]), 0),
    (report([{"id": "CVE-test"}]), 2),
    (report([{}]), 1),
    ({"dependencies": report([])["dependencies"] * 2}, 0),
])
def test_incomplete_or_failed_scan_is_rejected(data, status):
    with pytest.raises(ValueError):
        validate_report(INVENTORY, data, status)
