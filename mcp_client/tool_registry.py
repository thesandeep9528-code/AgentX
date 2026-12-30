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

    def register(self, tool: ToolInfo):
        key = (tool.server_name, tool.name)
        if key in self._tools:
            raise ValueError("Duplicate MCP tool.")
        Draft202012Validator.check_schema(tool.input_schema)
        if tool.output_schema:
            Draft202012Validator.check_schema(tool.output_schema)
        self._tools[key] = tool

    def get(self, server_name: str, tool_name: str) -> ToolInfo:
        try:
            return self._tools[(server_name, tool_name)]
        except KeyError:
            raise ValueError(f"Unknown tool: {server_name}/{tool_name}") from None

    def list_tools(self) -> list[dict]:
        return [tool.as_dict() for tool in self._tools.values()]
