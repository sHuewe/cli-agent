"""Generate a reviewable security coverage report from coverage.py JSON."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


SECURITY_MODULES = (
    "security/", "sandbox/", "native/", "settings/admin_config.py",
    "settings/project_config.py", "settings/sandbox_config.py",
    "platform/execution.py", "platform/telemetry.py",
    "platform/logging_setup.py", "platform/workspace_io.py",
    "platform/workspace_atomic_write.py", "platform/os_operations.py",
    "runtime/agent_mcp.py", "runtime/mcp_catalog.py", "runtime/agent_tools.py", "runtime/agent_prompt.py", "runtime/agent_tool_calls.py", "runtime/product_phase.py",
    "runtime/generic_knowledge.py", "runtime/tool_result_delivery.py",
    "runtime/sandbox_tools.py", "runtime/skills.py",
    "interfaces/agent_api.py", "interfaces/api_routes.py",
    "interfaces/browser_routes.py", "interfaces/session_persistence.py",
    "context/web_context.py", "workflows/flow_python_script.py",
    "workflows/flow_python_windows_bootstrap.py",
    "workflows/flow_filesystem_operations.py",
    "workflows/flow_filesystem_windows.py",
)


def _percent(covered: int, total: int) -> str:
    return f"{100 * covered / total:.2f}%" if total else "n/a"


def _row(name: str, stats: dict) -> str:
    line = _percent(stats["covered_lines"], stats["num_statements"])
    branch = _percent(stats.get("covered_branches", 0), stats.get("num_branches", 0))
    return (
        f"| {name} | {line} | {branch} | {stats['missing_lines']} | "
        f"{stats.get('missing_branches', 0)} |"
    )


def render_report(report: dict) -> str:
    if not report["meta"]["branch_coverage"]:
        raise ValueError("Audit report requires branch coverage data.")
    rows = [
        "# Security coverage",
        "",
        "Line and branch coverage are reported separately; platform-specific",
        "reports include code for the other platform. Combined coverage is a",
        "union of observed executions, not a guarantee on every platform.",
        "Abruptly killed processes may not flush data. Coverage is not a security certification.",
        "",
        "| Module | Lines | Branches | Missing lines | Missing branches |",
        "| --- | ---: | ---: | ---: | ---: |",
        _row("Entire measured package", report["totals"]),
    ]
    for path, entry in sorted(report["files"].items()):
        path = path.replace(chr(92), "/")
        if "cli_agent/" not in path:
            continue
        name = path.split("cli_agent/", 1)[1]
        if name.endswith("/__init__.py"):
            continue
        if any(name.startswith(prefix) if prefix.endswith("/") else name == prefix
               for prefix in SECURITY_MODULES):
            rows.append(_row(name, entry["summary"]))
    return "\n".join(rows) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(
        render_report(json.loads(args.input.read_text(encoding="utf-8"))),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
