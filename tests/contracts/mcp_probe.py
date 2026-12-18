"""Synthetic *real* stdio MCP peer. Only admin-approved tests launch it."""
from pathlib import Path
import sys

from mcp.server.fastmcp import FastMCP

if __name__ == "__main__":
    journal = Path(sys.argv[1])
    journal.write_text("started\n", encoding="utf-8")
    mcp = FastMCP("contract-probe", instructions="Synthetic tool peer.")

    @mcp.tool()
    def record(value: str) -> str:
        """Record a synthetic value in the external test journal."""
        with journal.open("a", encoding="utf-8") as file:
            file.write(value + "\n")
        return "external-result:" + value

    mcp.run(transport="stdio")
