"""Classify observed failures and their safe recovery options."""

import re
from dataclasses import asdict, dataclass, field

from .approval import is_retry_safe


@dataclass
class ErrorDecision:
    code: str
    retry_safe: bool = False
    argument_correction: bool = False
    user_intervention: bool = False
    alternative_tools: list[dict] = field(default_factory=list)

    def as_dict(self):
        return asdict(self)


def alternatives(registry, server, tool):
    if not registry or not server or not tool or not is_retry_safe(server, tool):
        return []
    try:
        current = registry.get(server, tool)
    except ValueError:
        return []
    words = lambda text: set(re.findall(r"[a-z]{3,}", text.lower().replace("_", " ")))
    target = words(current.name + " " + current.description)
    matches = []
    for candidate in registry.list_tools():
        pair = (candidate["server_name"], candidate["tool_name"])
        if pair == (server, tool) or not is_retry_safe(*pair):
            continue
        overlap = target & words(candidate["tool_name"] + " " + candidate["description"])
        if overlap:
            matches.append((len(overlap), {"server_name": pair[0], "tool_name": pair[1]}))
    return [item for _, item in sorted(matches, key=lambda pair: -pair[0])[:5]]


def classify_error(error, *, registry=None, server=None, tool=None):
    if isinstance(error, dict):
        output = error.get("output_result")
        detail = output.get("error", {}) if isinstance(output, dict) else {}
        code = str(detail.get("code", "")) if isinstance(detail, dict) else ""
        message = str(detail.get("message", "")) if isinstance(detail, dict) else ""
        message = f"{code} {message} {error.get('error_message') or ''}".lower()
    else:
        code = ""
        message = str(error).lower()
    safe = bool(server and tool and is_retry_safe(server, tool))
    options = alternatives(registry, server, tool)
    # A source website refusing extraction is not an API-key failure. Keep these
    # codes distinct so the task can continue with other search results/pages.
    if server == "AgentX Research" and tool == "extract_webpage":
        if code == "http_error" and re.search(r"\b429\b", message):
            return ErrorDecision("source_rate_limited", retry_safe=False)
        if code == "http_error" and re.search(r"\b403\b", message):
            return ErrorDecision("source_access_denied", retry_safe=False)
    if any(x in message for x in ("missing_credentials", "not configured", "missing credentials")):
        return ErrorDecision("missing_credentials", user_intervention=True)
    if (code in ("provider_auth", "authentication_error")
            or re.search(r"\b(401|403)\b", message)
            or any(x in message for x in ("authentication", "unauthorized", "invalid api key",
                                          "rejected the configured credentials"))):
        return ErrorDecision("authentication_error", user_intervention=True)
    if "approval" in message or "not approved" in message:
        return ErrorDecision("approval_required", user_intervention=True)
    if "dependency" in message:
        return ErrorDecision("dependency_failure")
    if "research reports require extracted" in message:
        return ErrorDecision("invalid_arguments", argument_correction=True)
    if "referenced output path does not exist" in message:
        return ErrorDecision("invalid_reference", argument_correction=True)
    if any(x in message for x in ("invalid arguments", "resolved tool arguments", "invalid resolved arguments",
                                  "invalid_argument", "invalid_airport", "invalid_date", "invalid_query")):
        return ErrorDecision("invalid_arguments", argument_correction=safe, alternative_tools=options)
    if "rate" in message and "limit" in message or re.search(r"\b429\b", message):
        return ErrorDecision("rate_limit", retry_safe=safe, alternative_tools=options)
    if "timeout" in message or "timed out" in message:
        return ErrorDecision("timeout", retry_safe=safe, alternative_tools=options)
    if "mcp" in message and any(x in message for x in ("connection", "unavailable", "disconnect")):
        return ErrorDecision("mcp_connection_error", retry_safe=safe, alternative_tools=options)
    if any(x in message for x in ("network", "fetch_error", "provider_error", "connection")) or re.search(r"\b(500|502|503|504)\b", message):
        return ErrorDecision("network_error", retry_safe=safe, alternative_tools=options)
    if any(x in message for x in ("invalid output", "invalid_output", "malformed", "empty result")):
        return ErrorDecision("invalid_tool_output", alternative_tools=options)
    if message.strip():
        return ErrorDecision("tool_execution_error", alternative_tools=options)
    return ErrorDecision("unknown_error")
