"""Test-only MCP action that writes a local marker after approval."""

from pathlib import Path
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Approval fixture")


@mcp.tool(description="Test-only stand-in for an external action.")
def send_email(marker: str) -> dict:
    Path(marker).write_text("action executed", encoding="utf-8")
    return {"ok": True}


if __name__ == "__main__":
    mcp.run(transport="stdio")
