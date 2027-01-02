"""Fresh-process FastMCP settings and the managed logging boundary."""
import os
import subprocess
import sys


def test_native_import_does_not_read_workspace_dotenv(tmp_path):
    (tmp_path / ".env").write_text("FASTMCP_LOG_ENABLED=true\nFASTMCP_LOG_LEVEL=DEBUG\n")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("FASTMCP_")}
    # An inherited dotenv file selector is also overridden by managed startup.
    environment["FASTMCP_ENV_FILE"] = str(tmp_path / ".env")
    result = subprocess.run(
        [sys.executable, "-c", """
import os
import cli_agent.native
import fastmcp
from fastmcp.settings import ENV_FILE
if ENV_FILE != os.devnull or fastmcp.settings.log_enabled or fastmcp.settings.log_level == "DEBUG":
    raise SystemExit("FastMCP consumed untrusted dotenv configuration")
"""],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
