"""Registry of tool metadata discovered through MCP."""

from dataclasses import dataclass

from jsonschema import Draft202012Validator


@dataclass(frozen=True)
class ToolInfo:
    server_name: str
    name: str
    description: str
    input_schema: dict
    output_schema: dict | None = None

    def as_dict(self):
        return {"server_name": self.server_name, "tool_name": self.name,
                "description": self.description, "input_schema": self.input_schema,
                "output_schema": self.output_schema}


class ToolRegistry:
    def __init__(self):
        self._tools: dict[tuple[str, str], ToolInfo] = {}
        self._availability: dict[str, bool] = {}

    def register(self, tool: ToolInfo, *, replace=False):
        key = (tool.server_name, tool.name)
        if key in self._tools and not replace:
            raise ValueError("Duplicate MCP tool.")
        Draft202012Validator.check_schema(tool.input_schema)
        if tool.output_schema:
            Draft202012Validator.check_schema(tool.output_schema)
        self._tools[key] = tool
        self._availability.setdefault(tool.server_name, True)

    def register_server(self, server_name: str, tools: list[ToolInfo]):
        """Atomically replace a server's discovered tool set."""
        if any(tool.server_name != server_name for tool in tools):
            raise ValueError("Tool server identity does not match.")
        candidate = ToolRegistry()
        for tool in tools:
            candidate.register(tool)
        retained = {key: value for key, value in self._tools.items() if key[0] != server_name}
        collisions = set(retained) & set(candidate._tools)
        if collisions:
            raise ValueError("Duplicate server-qualified MCP tool.")
        self._tools = {**retained, **candidate._tools}
        self._availability[server_name] = True

    def unregister_server(self, server_name: str):
        self._tools = {key: value for key, value in self._tools.items() if key[0] != server_name}
        self._availability.pop(server_name, None)

    def mark_server_available(self, server_name: str, available: bool):
        self._availability[server_name] = bool(available)

    def server_available(self, server_name: str) -> bool:
        return self._availability.get(server_name, False)

    def get(self, server_name: str, tool_name: str) -> ToolInfo:
        try:
            return self._tools[(server_name, tool_name)]
        except KeyError:
            raise ValueError(f"Unknown tool: {server_name}/{tool_name}") from None

    def list_tools(self, *, available_only=True) -> list[dict]:
        return [{**tool.as_dict(), "available": self.server_available(tool.server_name)}
                for tool in self._tools.values()
                if not available_only or self.server_available(tool.server_name)]
