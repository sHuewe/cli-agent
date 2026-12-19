"""Production Pydantic AI integration.

The explicit model-provider policy is the only permitted model-network
destination. Disable library background version requests and startup output.
"""
import os

os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
os.environ["FASTMCP_CHECK_FOR_UPDATES"] = "off"
