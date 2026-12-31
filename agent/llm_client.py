"""OpenAI JSON completion client for planning."""

import json
import re

from openai import APIConnectionError, APIError, APIStatusError, OpenAI, RateLimitError

from config import load_settings
from monitoring.event_manager import redact

MAX_SYSTEM_CHARS = 12_000
MAX_USER_CHARS = 60_000


def _compact_request_value(value, field=None, depth=0):
    """Keep recent, relevant JSON evidence while bounding every LLM request."""
    if depth > 12:
        return "[context depth limit]"
    if isinstance(value, str):
        if field in {"instruction", "original_instruction", "previous_instruction"}:
            limit = 12_000
        elif field in {"text", "content", "description", "snippet", "summary", "response"}:
            limit = 1_200
        else:
            limit = 1_500
        return value if len(value) <= limit else value[:limit] + " … [excerpt]"
    if isinstance(value, dict):
        items = list(value.items())
        if field == "available_prior_steps":
            items = items[-8:]
        elif field == "steps":
            items = items[-12:]
        else:
            items = items[:50]
        result = {str(key): _compact_request_value(item, str(key), depth + 1)
                  for key, item in items}
        if len(value) > len(items):
            result["_context_items_omitted"] = len(value) - len(items)
        return result
    if isinstance(value, (list, tuple)):
        if field == "available_tools":
            limit = 100
        elif field == "history":
            limit = 3
            value = value[-limit:]
        elif field in {"results", "flight_results", "airlines", "matches", "chunks", "flights"}:
            limit = 4
        else:
            limit = 10
        result = [_compact_request_value(item, field, depth + 1) for item in value[:limit]]
        if len(value) > limit:
            result.append(f"[{len(value) - limit} more items omitted]")
        return result
    return value


def bound_request_content(content, limit, *, parse_json=False):
    """Hard-limit request size so no model call can exceed context capacity."""
    content = str(content)
    if len(content) <= limit:
        return content
    if parse_json:
        try:
            parsed = json.loads(content)
            compacted = _compact_request_value(parsed)
            encoded = json.dumps(compacted, ensure_ascii=False, default=str)
            if len(encoded) <= limit:
                return encoded
            if isinstance(compacted, dict):
                essentials = {key: compacted[key] for key in
                              ("instruction", "objective", "max_steps", "available_tools", "checks")
                              if key in compacted}
                essentials["context_truncated"] = True
                encoded = json.dumps(essentials, ensure_ascii=False, default=str)
                if len(encoded) <= limit:
                    return encoded
        except (ValueError, TypeError, RecursionError):
            pass
    if limit <= 100:
        return content[:limit]
    return content[:limit - 40] + "\n[request content safely excerpted]"


class LLMError(RuntimeError):
    """A safe, user-facing OpenAI integration error."""


class LLMClient:
    def __init__(self, settings=None):
        self.settings = settings or load_settings()

    def complete_json(self, system: str, user: str) -> dict:
        if not self.settings.openai_api_key:
            raise LLMError("OPENAI_API_KEY is not configured.")
        system = bound_request_content(system, MAX_SYSTEM_CHARS)
        user = bound_request_content(user, MAX_USER_CHARS, parse_json=True)
        try:
            with OpenAI(api_key=self.settings.openai_api_key, timeout=45, max_retries=1) as client:
                response = client.chat.completions.create(
                    model=self.settings.model_name,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                    response_format={"type": "json_object"},
                )
            content = response.choices[0].message.content
            result = json.loads(content or "")
            if not isinstance(result, dict):
                raise ValueError
            return result
        except RateLimitError:
            raise LLMError("OpenAI rate limit reached. Try again later.") from None
        except APIConnectionError:
            raise LLMError("Could not connect to OpenAI.") from None
        except APIStatusError as exc:
            detail = getattr(exc, "message", "")
            if not isinstance(detail, str) or not detail.strip():
                body = getattr(exc, "body", None)
                if isinstance(body, dict):
                    error = body.get("error")
                    detail = error.get("message", "") if isinstance(error, dict) else ""
            detail = str(redact(detail, bounded=False)).strip()
            detail = re.sub(r"\s+", " ", detail)[:320]
            suffix = f": {detail}" if detail else ""
            raise LLMError(f"OpenAI returned HTTP {exc.status_code}{suffix}.") from None
        except APIError:
            raise LLMError("OpenAI request failed.") from None
        except (ValueError, IndexError, AttributeError):
            raise LLMError("OpenAI returned an invalid JSON response.") from None
