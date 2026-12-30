"""Default-deny policy for tools with external side effects."""

# These local server implementations have been reviewed for read-only operations
# or local report generation. New tools require approval until reviewed.
AUTOMATIC_TOOLS = {
    "AgentX Research": frozenset({"web_search", "extract_webpage", "summarize_sources"}),
    "AgentX Travel": frozenset({"search_flights", "compare_flights", "get_airline_details"}),
    "AgentX Documents": frozenset({"create_pdf", "create_excel", "save_report",
        "inspect_document", "search_document", "extract_document_data", "compare_documents_tool"}),
    "AgentX Utilities": frozenset({"calculate", "get_current_date", "format_data"}),
}


def requires_approval(server_name, tool_name):
    return tool_name not in AUTOMATIC_TOOLS.get(server_name, ())


def is_retry_safe(server_name, tool_name):
    """Only reviewed read-only tools may be retried automatically."""
    return (not requires_approval(server_name, tool_name)
            and server_name != "AgentX Documents")
