"""Check that the audit report distinguishes line and branch rates."""
from pathlib import Path
import runpy

import pytest


def test_security_report_does_not_use_combined_percentage():
    script = Path(__file__).resolve().parents[1] / "scripts/security_coverage_report.py"
    render = runpy.run_path(str(script))["render_report"]
    stats = {
        "covered_lines": 9, "num_statements": 10, "missing_lines": 1,
        "covered_branches": 2, "num_branches": 4, "missing_branches": 2,
    }
    report = {
        "meta": {"branch_coverage": True}, "totals": stats,
        "files": {
            "src/cli_agent/security/tls.py": {"summary": stats},
            "src/cli_agent/security/mcp_authorization.py": {"summary": stats},
            "src/cli_agent/runtime/agent_tools.py": {"summary": stats},
            "src/cli_agent/runtime/agent_prompt.py": {"summary": stats},
            "src/cli_agent/runtime/mcp_catalog.py": {"summary": stats},
            "src/cli_agent/native/provider.py": {"summary": stats},
            "src/cli_agent/native/deferred.py": {"summary": stats},
            "src/cli_agent/runtime/product_phase.py": {"summary": stats},
            "src/cli_agent/runtime/generic_knowledge.py": {"summary": stats},
            "src/cli_agent/runtime/tool_result_delivery.py": {"summary": stats},
            "src/cli_agent/data/data_core.py": {"summary": stats},
        },
    }
    result = render(report)
    assert "| Entire measured package | 90.00% | 50.00% | 1 | 2 |" in result
    assert "| security/tls.py | 90.00% | 50.00% | 1 | 2 |" in result
    for module in ("security/mcp_authorization.py", "runtime/agent_tools.py",
                   "runtime/agent_prompt.py", "runtime/mcp_catalog.py", "native/provider.py", "native/deferred.py", "runtime/product_phase.py",
                   "runtime/generic_knowledge.py", "runtime/tool_result_delivery.py"):
        assert f"| {module} | 90.00% | 50.00% | 1 | 2 |" in result
    assert "data_core" not in result
    report["meta"]["branch_coverage"] = False
    with pytest.raises(ValueError, match="branch coverage"):
        render(report)
