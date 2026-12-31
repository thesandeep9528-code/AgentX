"""Sanitized execution events with asynchronous, independent subscriptions."""

import asyncio
import json
import re
import threading
import uuid
import warnings
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from config import load_settings

SENSITIVE = re.compile(r"(?i)(api.?key|password|passwd|secret|token|authorization|credential|private.?key|client.?id)")
INLINE = re.compile(r"(?i)(bearer\s+)[^\s,;]+|((?:api[_-]?key|password|secret|token)\s*[=:]\s*)[^\s&,;]+|\bsk-[A-Za-z0-9_-]{8,}")
LIMIT = 1000


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def redact(value, depth=0, secrets=None, bounded=True):
    """Bound monitoring data and remove credential fields and known secret values."""
    if secrets is None:
        settings = load_settings()
        secrets = (settings.openai_api_key, settings.web_search_api_key,
                   settings.tavily_api_key, settings.serpapi_key, settings.amadeus_client_id,
                   settings.amadeus_client_secret)
    if depth > (5 if bounded else 30):
        return "[truncated]"
    if isinstance(value, dict):
        items = list(value.items())
        result = {str(k): "[redacted]" if SENSITIVE.search(str(k)) else redact(v, depth + 1, secrets, bounded)
                  for k, v in (items[:20] if bounded else items)}
        if bounded and len(items) > 20:
            result["…"] = "[truncated]"
        return result
    if isinstance(value, (list, tuple)):
        result = [redact(item, depth + 1, secrets, bounded) for item in (value[:20] if bounded else value)]
        if bounded and len(value) > 20:
            result.append("[truncated]")
        return result
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[redacted]")
        if value.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, (dict, list)):
                    cleaned = redact(parsed, depth + 1, secrets, bounded)
                    return value if cleaned == parsed else json.dumps(cleaned, ensure_ascii=False)
            except (ValueError, RecursionError):
                pass
        value = INLINE.sub("[redacted]", value)
        value = re.sub(r"""(?i)(["'](?:password|secret|token|api[_-]?key|authorization)["']\s*:\s*)(["'])(.*?)\2""",
                       r'\1"[redacted]"', value)
        # Monitoring summaries omit query strings. Stored records retain ordinary
        # source parameters while removing credential-like parameters.
        def clean_url(match):
            if bounded:
                return match.group(1) + "?[redacted]"
            try:
                parts = urlsplit(match.group(0))
                pairs = [(k, "[redacted]" if SENSITIVE.search(k) or k.lower() in
                          {"key", "sig", "signature", "auth", "session", "code"} else v)
                         for k, v in parse_qsl(parts.query, keep_blank_values=True)]
                return urlunsplit(parts._replace(query=urlencode(pairs)))
            except ValueError:
                return match.group(1) + "?[redacted]"
        value = re.sub(r"(https?://[^\s?]+)\?[^\s]+", clean_url, value)
        return value if not bounded or len(value) <= LIMIT else value[:LIMIT] + "… [truncated]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(str(value), depth + 1, secrets, bounded)


def summary(value):
    clean = redact(value)
    text = json.dumps(clean, ensure_ascii=False, default=str)
    return clean if len(text) <= 4000 else text[:4000] + "… [truncated]"


def monitoring_warning():
    try:
        warnings.warn("AgentX monitoring storage is unavailable; execution continues.", RuntimeWarning, stacklevel=2)
    except RuntimeWarning:
        pass


class EventManager:
    def __init__(self, sink=None):
        self._subscribers = set()
        self._sequence = 0
        self._lock = threading.RLock()
        self._sink = sink
        self._sink_keys = set()
        self._steps = {}
        self._servers = {}
        self.manager_id = str(uuid.uuid4())

    def attach_logger(self, logger):
        with self._lock:
            key = id(logger.logger) if logger.logger is not None else id(logger)
            if key not in self._sink_keys:
                previous = self._sink
                def write(event):
                    if previous:
                        previous(event)
                    logger.record_event(event)
                self._sink = write
                self._sink_keys.add(key)

    def emit(self, event_type: str, task_id: str | None, **data) -> dict:
        with self._lock:
            if event_type.startswith("server.") and data.get("server_name"):
                self._servers[data["server_name"]] = {key: data.get(key) for key in
                    ("connection_id", "module", "server_name")}
            step_id = data.get("step_id")
            key = (task_id, step_id)
            if step_id:
                metadata = self._steps.setdefault(key, {})
                for field in ("tool_name", "server_name", "depends_on", "input_summary",
                              "output_summary", "duration", "error_message", "status"):
                    if field in data:
                        metadata[field] = redact(data[field])
            else:
                metadata = {}
            self._sequence += 1
            details = redact({**metadata, **data})
            for field in ("input_summary", "output_summary"):
                if field in details:
                    details[field] = summary(details[field])
            event = {"event_id": str(uuid.uuid4()), "manager_id": self.manager_id,
                     "sequence": self._sequence, "type": event_type, "event_type": event_type,
                     "task_id": task_id, "step_id": step_id,
                     "tool_name": details.get("tool_name"), "server_name": details.get("server_name"),
                     "status": details.get("status"), "timestamp": utc_now(),
                     "duration": details.get("duration"), "input_summary": details.get("input_summary"),
                     "output_summary": details.get("output_summary"),
                     "error_message": details.get("error_message", details.get("error")), "data": details}
            if self._sink:
                try:
                    self._sink(event)
                except Exception:
                    monitoring_warning()
            for loop, queue in tuple(self._subscribers):
                def deliver(q=queue, item=event):
                    if q.full():
                        q.get_nowait()
                    q.put_nowait(item)
                try:
                    if loop is asyncio.get_running_loop():
                        deliver()
                    else:
                        loop.call_soon_threadsafe(deliver)
                except RuntimeError:
                    if loop.is_closed():
                        self._subscribers.discard((loop, queue))
                    else:
                        try:
                            loop.call_soon_threadsafe(deliver)
                        except RuntimeError:
                            self._subscribers.discard((loop, queue))
            if event_type == "task.completed":
                for step_key in [k for k in self._steps if k[0] == task_id]:
                    del self._steps[step_key]
            return event

    def server_connection_lost(self, server_name):
        with self._lock:
            info = self._servers.get(server_name)
            if info:
                self.emit("server.disconnected", None, **info, status="disconnected",
                          error_message="MCP connection was lost.")

    def server_interaction(self, server_name):
        with self._lock:
            info = self._servers.get(server_name)
            if info:
                self.emit("server.interaction", None, **info, status="connected", last_interaction=utc_now())

    @asynccontextmanager
    async def subscribe(self, capacity: int = 256):
        if capacity < 1:
            raise ValueError("Event capacity must be positive.")
        queue = asyncio.Queue(maxsize=capacity)
        subscription = (asyncio.get_running_loop(), queue)
        with self._lock:
            self._subscribers.add(subscription)
        try:
            yield queue
        finally:
            with self._lock:
                self._subscribers.discard(subscription)
