"""Test-only MCP server that exits during a call."""

import os

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Crash fixture")


@mcp.tool(description="Terminate this test server during the call.")
def terminate() -> dict:
    os._exit(1)


if __name__ == "__main__":
    mcp.run(transport="stdio")
