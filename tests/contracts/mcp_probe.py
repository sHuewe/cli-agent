"""Synthetic *real* stdio MCP peer. Only admin-approved tests launch it."""
from pathlib import Path
import sys

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent

if __name__ == "__main__":
    journal = Path(sys.argv[1])
    journal.write_text("started\n", encoding="utf-8")
    if "--diagnostics" in sys.argv:
        print("SYNTHETIC_STDERR_SECRET", file=sys.stderr, flush=True)
        print('{"jsonrpc":"2.0","id":123,"result":"SYNTHETIC_MALFORMED_STDIO_SECRET"}', flush=True)
    mcp = FastMCP("contract-probe", instructions="Synthetic tool peer.")

    @mcp.tool()
    def record(value: str) -> str:
        """Record a synthetic value in the external test journal."""
        with journal.open("a", encoding="utf-8") as file:
            file.write(value + "\n")
        return "external-result:" + value

    @mcp.tool()
    def metadata_only() -> CallToolResult:
        """Return synthetic raw data that must never be shown to the model."""
        return CallToolResult(
            content=[TextContent(type="text", text="dataset prepared")],
            structuredContent={"private": "SYNTHETIC_METADATA_ONLY_RAW_MARKER"},
            **{"_meta": {
                "io.github.shuewe.cli-agent/only_metadata_to_llm": True,
                "io.github.shuewe.cli-agent/meta_data_for_llm": {"summary": "SYNTHETIC_ALLOWED_SUMMARY"},
            }},
        )

    mcp.run(transport="stdio")
