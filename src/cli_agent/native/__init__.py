"""Production Pydantic AI integration.

The explicit model-provider policy is the only permitted model-network
destination. Disable library background version requests and startup output.
"""
import os

os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
os.environ["FASTMCP_CHECK_FOR_UPDATES"] = "off"
# FastMCP's Settings loads a cwd .env unless configured before first import.
# Do not let a workspace turn on dependency diagnostics or alter settings.
os.environ["FASTMCP_ENV_FILE"] = os.devnull
os.environ["FASTMCP_LOG_ENABLED"] = "false"
