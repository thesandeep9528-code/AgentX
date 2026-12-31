"""Shared result and HTTP helpers for the MCP servers."""

import logging

import httpx

# SerpApi authenticates with an API-key query parameter. httpx logs the full
# request URL at INFO, so suppress those request logs before any provider call.
logging.getLogger("httpx").setLevel(logging.WARNING)


def success(**data):
    return {"ok": True, **data}


def failure(code: str, message: str):
    return {"ok": False, "error": {"code": code, "message": message}}


def request_json(method: str, url: str, **kwargs):
    """Avoid returning response bodies or exception strings that may contain secrets."""
    try:
        response = httpx.request(method, url, timeout=20, follow_redirects=False, **kwargs)
        if not response.is_success:
            return None, failure("http_error", f"Provider returned HTTP {response.status_code}.")
        data = response.json()
        if not isinstance(data, dict):
            return None, failure("provider_error", "Provider returned an unexpected JSON response.")
        return data, None
    except (httpx.HTTPError, ValueError):
        return None, failure("provider_error", "Provider request failed or returned invalid JSON.")
