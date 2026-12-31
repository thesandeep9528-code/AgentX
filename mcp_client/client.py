"""MCP stdio and remote Streamable HTTP session helpers."""

import asyncio
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from .tool_registry import ToolInfo


async def connect_session(stack, parameters: StdioServerParameters):
    read, write = await stack.enter_async_context(stdio_client(parameters))
    session = await stack.enter_async_context(ClientSession(read, write))
    initialized = await session.initialize()
    server_name = initialized.serverInfo.name
    tools = []
    cursor = None
    seen_cursors = set()
    while True:
        page = await session.list_tools(cursor=cursor)
        tools.extend(ToolInfo(server_name, tool.name, tool.description or "", tool.inputSchema,
                              getattr(tool, "outputSchema", None))
                     for tool in page.tools)
        cursor = page.nextCursor
        if not cursor:
            break
        if cursor in seen_cursors:
            raise ValueError("Repeated MCP pagination cursor.")
        seen_cursors.add(cursor)
    return server_name, tools, session


async def discover_session(stack, parameters: StdioServerParameters) -> tuple[str, list[ToolInfo]]:
    name, tools, _ = await connect_session(stack, parameters)
    return name, tools


class RemoteMCPClient:
    """Official Streamable HTTP MCP client with reconnect without call replay."""
    def __init__(self, config, *, httpx_client_factory=None):
        self.config = config
        self.httpx_client_factory = httpx_client_factory
        self._stack = None
        self.session = None
        self.server_name = config.display_name

    async def __aenter__(self):
        await self._open()
        return self

    async def __aexit__(self, *exc):
        await self._close()

    async def _close(self):
        if self._stack is not None:
            stack, self._stack = self._stack, None
            self.session = None
            await stack.aclose()

    async def _open(self):
        from contextlib import AsyncExitStack
        stack = AsyncExitStack()
        await stack.__aenter__()
        try:
            client_kwargs = {"headers": self.config.auth_headers(),
                             "timeout": httpx.Timeout(self.config.timeout_seconds,
                                                       read=max(30, self.config.timeout_seconds))}
            if self.httpx_client_factory is not None:
                http_client = self.httpx_client_factory(**client_kwargs)
            else:
                http_client = create_mcp_http_client(**client_kwargs)
            await stack.enter_async_context(http_client)
            read, write, _ = await stack.enter_async_context(
                streamable_http_client(self.config.endpoint, http_client=http_client))
            session = await stack.enter_async_context(ClientSession(read, write))
            initialized = await session.initialize()
            if not initialized.serverInfo.name.strip():
                raise ValueError("Remote MCP server has no identity.")
            self.session = session
            self.server_name = self.config.display_name
            self._stack = stack
        except BaseException:
            await stack.aclose()
            raise

    async def reconnect(self):
        await self._close()
        await self._open()

    async def list_tools(self, cursor=None):
        return await self.session.list_tools(cursor=cursor)

    async def call_tool(self, name, arguments=None):
        try:
            return await self.session.call_tool(name, arguments=arguments)
        except Exception:
            try:
                await self.reconnect()
            except Exception:
                pass
            # The failed call is never replayed because a remote side effect may have occurred.
            raise RuntimeError("Remote MCP call failed. The server connection was refreshed when possible.") from None

    async def send_ping(self):
        try:
            return await self.session.send_ping()
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.reconnect()
            return await self.session.send_ping()


async def connect_remote_session(stack, config, *, httpx_client_factory=None):
    client = RemoteMCPClient(config, httpx_client_factory=httpx_client_factory)
    await stack.enter_async_context(client)
    tools = []
    cursor, seen_cursors = None, set()
    while True:
        page = await client.list_tools(cursor=cursor)
        tools.extend(ToolInfo(config.display_name, tool.name, tool.description or "",
                              tool.inputSchema, getattr(tool, "outputSchema", None))
                     for tool in page.tools)
        cursor = page.nextCursor
        if not cursor:
            break
        if cursor in seen_cursors:
            raise ValueError("Repeated MCP pagination cursor.")
        seen_cursors.add(cursor)
    return config.display_name, tools, client
