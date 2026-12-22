"""Exercise the actual Windows policy publication helpers without touching machine policy."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from cli_agent.settings.admin_config import load_admin_config


@pytest.mark.skipif(sys.platform != "win32", reason="Windows policy ACL and rename semantics")
@pytest.mark.parametrize("powershell_name", ["powershell.exe", "pwsh.exe"])
def test_windows_policy_publication_retains_old_policy_on_failure(tmp_path, powershell_name):
    import ctypes

    powershell = shutil.which(powershell_name)
    if not powershell or not ctypes.windll.shell32.IsUserAnAdmin():
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail(f"Windows CI must provide elevated {powershell_name} for the policy contract")
        pytest.skip(f"This isolated ACL test requires elevated {powershell_name}")

    root = Path(__file__).resolve().parents[1]
    # GitHub Actions uses PowerShell 7 as its parent shell. Let the child
    # select its own built-in module paths rather than inheriting another
    # edition's PSModulePath (including incompatible Security modules).
    env = {name: value for name, value in os.environ.items() if name.upper() != "PSMODULEPATH"}
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(root / "tests/check_windows_policy_publish.ps1"),
         str(root / "scripts/setup-admin-config.ps1"), str(tmp_path)],
        capture_output=True, text=True, errors="replace", timeout=90, env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for name in ("after-write-failure.toml", "after-rename-failure.toml"):
        policy = load_admin_config(tmp_path / name)
        assert policy.security_audit_enabled
        assert not policy.network.model_allowed_hosts
        assert not policy.network.mcp_allowed_hosts
        assert policy.minimum_output_ai_label == "inline"
    replacement = load_admin_config(tmp_path / "replacement.toml")
    assert not replacement.security_audit_enabled
    assert "localhost" in replacement.network.model_allowed_hosts
