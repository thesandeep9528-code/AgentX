"""MCP stdio discovery helpers. Tool execution is intentionally out of scope."""

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .tool_registry import ToolInfo


async def discover_session(stack, parameters: StdioServerParameters) -> tuple[str, list[ToolInfo]]:
    read, write = await stack.enter_async_context(stdio_client(parameters))
    session = await stack.enter_async_context(ClientSession(read, write))
    initialized = await session.initialize()
    server_name = initialized.serverInfo.name
    tools = []
    cursor = None
    seen_cursors = set()
    while True:
        page = await session.list_tools(cursor=cursor)
        tools.extend(ToolInfo(server_name, tool.name, tool.description or "", tool.inputSchema)
                     for tool in page.tools)
        cursor = page.nextCursor
        if not cursor:
            break
        if cursor in seen_cursors:
            raise ValueError("Repeated MCP pagination cursor.")
        seen_cursors.add(cursor)
    return server_name, tools
