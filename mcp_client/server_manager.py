"""Discover the four local MCP servers using independent stdio sessions."""

import asyncio
import sys
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from mcp import StdioServerParameters
from monitoring.event_manager import utc_now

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
async def connected_servers(modules=None, events=None):
    registry = ToolRegistry()
    errors = {}
    names = set()
    sessions = {}
    connection_info = {}
    heartbeat = None
    body_error = None

    def report(kind, info, status, **extra):
        if events:
            events.emit(kind, None, **info, status=status, **extra)

    async def ping_servers():
        while True:
            await asyncio.sleep(15)
            for name, session in tuple(sessions.items()):
                info = connection_info[name]
                try:
                    await asyncio.wait_for(session.send_ping(), timeout=5)
                    report("server.heartbeat", info, "connected", last_interaction=utc_now())
                except Exception:
                    report("server.disconnected", info, "disconnected", error_message="MCP ping failed.")

    # MCP transports use task-local cancellation scopes. Close in reverse order.
    async with AsyncExitStack() as stack:
        for module in SERVER_MODULES if modules is None else modules:
            info = {"connection_id": str(uuid.uuid4()), "module": module, "server_name": module}
            params = StdioServerParameters(command=sys.executable,
                args=["-m", f"mcp_servers.{module}"], cwd=str(ROOT))
            for attempt in range(2 if events else 1):
                connection = await stack.enter_async_context(AsyncExitStack())
                report("server.connecting" if attempt == 0 else "server.reconnecting", info,
                       "connecting" if attempt == 0 else "reconnecting")
                try:
                    async with asyncio.timeout(30):
                        name, tools, session = await connect_session(connection, params)
                    if name in names:
                        raise ValueError("Duplicate server name.")
                    candidate = ToolRegistry()
                    for tool in tools:
                        candidate.register(tool)
                    for tool in tools:
                        registry.register(tool)
                    names.add(name)
                    sessions[name] = session
                    info["server_name"] = name
                    connection_info[name] = info
                    report("server.connected", info, "connected", tools=[t.name for t in tools],
                           last_interaction=utc_now())
                    break
                except Exception:
                    errors[module] = "MCP server connection or discovery failed."
                    report("server.connection_failed", info, "connection_failed", error_message=errors[module])
                    await connection.aclose()
            if module in errors and info["server_name"] in sessions:
                del errors[module]
        if events and sessions:
            heartbeat = asyncio.create_task(ping_servers())
        try:
            yield DiscoveryResult(registry, errors, sessions)
        except BaseException as exc:
            # Close MCP task groups normally before propagating caller errors.
            body_error = exc
        finally:
            if heartbeat:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            for info in connection_info.values():
                report("server.disconnected", info, "disconnected")
    if body_error is not None:
        raise body_error


async def discover_tools() -> DiscoveryResult:
    async with connected_servers() as result:
        return DiscoveryResult(result.registry, result.errors, {})
