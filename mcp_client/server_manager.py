"""Discover the four local MCP servers using independent stdio sessions."""

import asyncio
import os
import sys
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from mcp import StdioServerParameters
from config import load_settings
from monitoring.event_manager import utc_now

from .remote_config import load_remote_server_configs
from .client import connect_remote_session, connect_session
from .tool_registry import ToolRegistry

ROOT = Path(__file__).resolve().parents[1]
SERVER_MODULES = ("research_server", "travel_server", "document_server", "utility_server")


@dataclass
class DiscoveryResult:
    registry: ToolRegistry
    errors: dict[str, str]
    sessions: dict
    unavailable: dict[str, str] | None = None


@asynccontextmanager
async def connected_servers(modules=None, events=None, *, remote_configs=None, include_local=None):
    registry = ToolRegistry()
    errors = {}
    unavailable = {}
    names = set()
    sessions = {}
    connection_info = {}
    heartbeat = None
    body_error = None
    if include_local is None:
        include_local = os.getenv("AGENTX_ENABLE_LOCAL_MCP", "0" if os.getenv("VERCEL") == "1" else "1") not in (
            "0", "false", "False", "no")
    remote_configs = load_remote_server_configs(include_disabled=False) if remote_configs is None else remote_configs
    local_modules = (SERVER_MODULES if modules is None else modules) if include_local else ()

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
        for module in local_modules:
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

                    server_tools = tools
                    disabled_tools = {}
                    if module == "travel_server":
                        settings = load_settings()
                        if not settings.serpapi_key:
                            disabled_tools["search_flights"] = "Google Flights search is unavailable: configure SERPAPI_KEY."
                        if not settings.amadeus_client_id or not settings.amadeus_client_secret:
                            disabled_tools["get_airline_details"] = (
                                "Airline lookup is unavailable: configure both Amadeus credentials.")
                        server_tools = [tool for tool in tools if tool.name not in disabled_tools]
                        if disabled_tools:
                            unavailable[module] = "; ".join(disabled_tools.values())

                    for tool in server_tools:
                        registry.register(tool)
                    registry.mark_server_available(name, True)
                    names.add(name)
                    sessions[name] = session
                    info["server_name"] = name
                    connection_info[name] = info
                    report("server.connected", info, "connected", tools=[t.name for t in server_tools],
                           last_interaction=utc_now())
                    if disabled_tools:
                        report("server.tools_disabled", info, "connected", tools=[t.name for t in server_tools],
                               unavailable_tools=disabled_tools, error_message="; ".join(disabled_tools.values()))
                    break
                except Exception:
                    errors[module] = "MCP server connection or discovery failed."
                    report("server.connection_failed", info, "connection_failed", error_message=errors[module])
                    await connection.aclose()
            if module in errors and info["server_name"] in sessions:
                del errors[module]
        for remote in remote_configs:
            if not remote.enabled:
                continue
            info = {"connection_id": str(uuid.uuid4()), "module": remote.server_id,
                    "server_name": remote.display_name, "endpoint": remote.endpoint,
                    "transport": remote.transport}
            report("server.connecting", info, "connecting")
            try:
                async with asyncio.timeout(remote.timeout_seconds + 5):
                    name, tools, session = await connect_remote_session(stack, remote)
                if name in names:
                    raise ValueError("Duplicate configured MCP server display name.")
                candidate = ToolRegistry()
                for tool in tools:
                    candidate.register(tool)
                for tool in tools:
                    registry.register(tool)
                registry.mark_server_available(name, True)
                names.add(name)
                sessions[name] = session
                connection_info[name] = info
                report("server.connected", info, "connected", tools=[t.name for t in tools],
                       last_interaction=utc_now())
            except Exception:
                errors[remote.server_id] = "Remote MCP connection or tool discovery failed."
                report("server.connection_failed", info, "connection_failed",
                       error_message=errors[remote.server_id])
        if events and sessions:
            heartbeat = asyncio.create_task(ping_servers())
        try:
            yield DiscoveryResult(registry, errors, sessions, unavailable)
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
        return DiscoveryResult(result.registry, result.errors, {}, result.unavailable)
