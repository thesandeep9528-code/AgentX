"""Discover the four local MCP servers using independent stdio sessions."""

import asyncio
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path

from mcp import StdioServerParameters

from .client import discover_session
from .tool_registry import ToolRegistry

ROOT = Path(__file__).resolve().parents[1]
SERVER_MODULES = ("research_server", "travel_server", "document_server", "utility_server")


@dataclass
class DiscoveryResult:
    registry: ToolRegistry
    errors: dict[str, str]


async def discover_tools() -> DiscoveryResult:
    registry = ToolRegistry()
    errors = {}
    names = set()
    # MCP transports use task-local cancellation scopes. Close in reverse order.
    async with AsyncExitStack() as stack:
        for module in SERVER_MODULES:
            connection = await stack.enter_async_context(AsyncExitStack())
            params = StdioServerParameters(command=sys.executable,
                args=["-m", f"mcp_servers.{module}"], cwd=str(ROOT))
            try:
                async with asyncio.timeout(30):
                    name, tools = await discover_session(connection, params)
                if name in names:
                    raise ValueError("Duplicate server name.")
                # Validate the entire server before publishing its tools.
                candidate = ToolRegistry()
                for tool in tools:
                    candidate.register(tool)
                for tool in tools:
                    registry.register(tool)
                names.add(name)
            except Exception:
                errors[module] = "MCP server connection or discovery failed."
                await connection.aclose()
    return DiscoveryResult(registry, errors)
