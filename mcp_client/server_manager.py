"""Discover the four local MCP servers using independent stdio sessions."""

import asyncio
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from mcp import StdioServerParameters

from .client import connect_session
from .tool_registry import ToolRegistry

ROOT = Path(__file__).resolve().parents[1]
SERVER_MODULES = ("research_server", "travel_server", "document_server", "utility_server")


@dataclass
class DiscoveryResult:
    registry: ToolRegistry
    errors: dict[str, str]
    sessions: dict


@asynccontextmanager
async def connected_servers(modules=None):
    registry = ToolRegistry()
    errors = {}
    names = set()
    sessions = {}
    body_error = None
    # MCP transports use task-local cancellation scopes. Close in reverse order.
    async with AsyncExitStack() as stack:
        for module in SERVER_MODULES if modules is None else modules:
            connection = await stack.enter_async_context(AsyncExitStack())
            params = StdioServerParameters(command=sys.executable,
                args=["-m", f"mcp_servers.{module}"], cwd=str(ROOT))
            try:
                async with asyncio.timeout(30):
                    name, tools, session = await connect_session(connection, params)
                if name in names:
                    raise ValueError("Duplicate server name.")
                # Validate the entire server before publishing its tools.
                candidate = ToolRegistry()
                for tool in tools:
                    candidate.register(tool)
                for tool in tools:
                    registry.register(tool)
                names.add(name)
                sessions[name] = session
            except Exception:
                errors[module] = "MCP server connection or discovery failed."
                await connection.aclose()
        try:
            yield DiscoveryResult(registry, errors, sessions)
        except BaseException as exc:
            # Close MCP task groups normally before propagating caller errors.
            body_error = exc
    if body_error is not None:
        raise body_error


async def discover_tools() -> DiscoveryResult:
    async with connected_servers() as result:
        return DiscoveryResult(result.registry, result.errors, {})
