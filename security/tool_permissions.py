"""Default-deny MCP tool classification and schema validation."""

import re
from dataclasses import dataclass

from jsonschema import Draft202012Validator

from agent.approval import AUTOMATIC_TOOLS

SENSITIVE = re.compile(
    r"(?i)(delete|remove|send|publish|purchase|book|transfer|payment|charge|write|update|create_user)"
)
FINANCIAL = re.compile(r"(?i)(payment|purchase|book|transfer|charge|refund|financial)")


@dataclass(frozen=True)
class ToolPermission:
    category: str
    read_only: bool
    external: bool
    sensitive: bool
    requires_approval: bool
    server_trusted: bool


def classify_tool(server_name: str, tool_name: str) -> ToolPermission:
    reviewed = tool_name in AUTOMATIC_TOOLS.get(server_name, ())
    if not reviewed:
        return ToolPermission("external_communication", False, True, True, True, False)
    if server_name == "AgentX Documents" and tool_name in {
        "create_pdf",
        "create_excel",
        "save_report",
    }:
        return ToolPermission("data_modification", False, False, False, False, True)
    if server_name in {
        "AgentX Research",
        "AgentX Travel",
        "AgentX Utilities",
    } or tool_name in {
        "inspect_document",
        "search_document",
        "extract_document_data",
        "compare_documents_tool",
    }:
        return ToolPermission(
            "read_only",
            True,
            server_name in {"AgentX Research", "AgentX Travel"},
            False,
            False,
            True,
        )
    return ToolPermission("external_communication", False, True, True, True, False)


def validate_tool_arguments(tool, arguments):
    schema = dict(tool.input_schema)
    schema.setdefault("additionalProperties", False)
    errors = list(Draft202012Validator(schema).iter_errors(arguments))
    if errors:
        raise ValueError("Tool arguments do not match the discovered MCP schema.")


def approval_required(server_name: str, tool_name: str) -> bool:
    permission = classify_tool(server_name, tool_name)
    return permission.requires_approval or permission.sensitive
