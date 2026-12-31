"""Stateless FastAPI surface for deployment behind a serverless adapter.

Long-running work is submitted to a durable queue and must be run by a separate
worker. Event streaming reads the persisted local event journal only; use a
PostgreSQL event repository adapter before enabling it in production.
"""

import hmac
import json
import os
import re
import time
from collections import deque
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, model_validator

from config import load_settings
from monitoring.event_manager import redact
from monitoring.execution_logger import HistoryStore
from monitoring.health_checker import check_health
from services.storage_interface import create_storage as create_file_storage
from services.task_queue import QueueNotConfigured, create_task_queue

app = FastAPI(title="AgentX API", version="10")
_rate_windows = {}
load_settings()


class TaskSubmission(BaseModel):
    instruction: str = Field(min_length=1, max_length=20_000)
    context: dict = Field(default_factory=dict, max_length=100)

    @model_validator(mode="after")
    def validate_context_size(self):
        if len(json.dumps(self.context, default=str).encode("utf-8")) > 100_000:
            raise ValueError("Task context is too large.")
        return self


def _authorize(authorization):
    expected = os.getenv("AGENTX_API_BEARER_TOKEN", "")
    if not expected:
        raise HTTPException(503, "API authentication is not configured.")
    supplied = (authorization or "").removeprefix("Bearer ")
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(401, "Authentication required.")


def _rate_limit(request):
    """Small local guard; production deployments must also rate limit at the edge."""
    key = request.client.host if request.client else "unknown"
    now = time.monotonic()
    entries = _rate_windows.setdefault(key, deque())
    while entries and now - entries[0] > 60:
        entries.popleft()
    if len(entries) >= 30:
        raise HTTPException(429, "Request rate limit exceeded.")
    entries.append(now)
    for stale in [item for item, values in _rate_windows.items() if not values or now - values[-1] > 120]:
        _rate_windows.pop(stale, None)


@app.get("/api/health")
async def health():
    result = await check_health()
    return JSONResponse(result, status_code=200 if result.get("status") == "healthy" else 503)


@app.post("/api/tasks", status_code=202)
async def submit_task(body: TaskSubmission, request: Request,
                      authorization: str | None = Header(default=None),
                      idempotency_key: str | None = Header(default=None)):
    _authorize(authorization)
    _rate_limit(request)
    if not idempotency_key or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", idempotency_key):
        raise HTTPException(400, "A valid Idempotency-Key header is required.")
    try:
        queue = create_task_queue()
        task_id = queue.submit({"instruction": body.instruction, "context": body.context}, idempotency_key)
    except QueueNotConfigured as exc:
        raise HTTPException(503, str(exc)) from None
    except Exception:
        raise HTTPException(503, "Task queue is unavailable.") from None
    return {"task_id": task_id, "status": "queued"}


@app.get("/api/tasks/{task_id}")
async def task_status(task_id: str, authorization: str | None = Header(default=None)):
    _authorize(authorization)
    if not re.fullmatch(r"[A-Za-z0-9-]{1,80}", task_id):
        raise HTTPException(404, "Task not found.")
    try:
        result = create_task_queue().get(task_id)
    except Exception:
        raise HTTPException(503, "Task queue is unavailable.") from None
    if result is None:
        raise HTTPException(404, "Task not found.")
    result.pop("payload", None)
    return redact(result, bounded=True)


@app.get("/api/files/{namespace}/{key:path}")
async def get_file(namespace: str, key: str, authorization: str | None = Header(default=None)):
    _authorize(authorization)
    if namespace != "reports":
        raise HTTPException(404, "File not found.")
    try:
        storage = create_file_storage()
        item = storage.get(namespace, key)
    except (ValueError, RuntimeError):
        raise HTTPException(404, "File not found.") from None
    except Exception:
        raise HTTPException(503, "File storage is unavailable.") from None
    if item is None:
        raise HTTPException(404, "File not found.")
    filename = key.rsplit("/", 1)[-1].replace('"', "")
    return Response(item[0], media_type=item[1],
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/tasks/{task_id}/events")
async def task_events(task_id: str, request: Request, authorization: str | None = Header(default=None),
                      last_event_id: str | None = Header(default=None, alias="Last-Event-ID")):
    _authorize(authorization)
    if os.getenv("VERCEL") == "1" or os.getenv("AGENTX_ENV") == "production":
        raise HTTPException(503, "Production event streaming needs the PostgreSQL event repository adapter.")
    try:
        cursor = int(last_event_id or "0")
        if cursor < 0:
            raise ValueError
    except ValueError:
        raise HTTPException(400, "Invalid Last-Event-ID.") from None
    history = HistoryStore()

    async def stream():
        nonlocal cursor
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and not await request.is_disconnected():
            try:
                rows = history.query("SELECT rowid,event_json FROM event_journal WHERE task_id=? AND rowid>? ORDER BY rowid LIMIT 100",
                                     (task_id, cursor))
            except Exception:
                return
            for row in rows:
                cursor = row["rowid"]
                yield f"id: {cursor}\ndata: {json.dumps(json.loads(row['event_json']), ensure_ascii=False)}\n\n"
            if rows:
                continue
            task = history.query("SELECT status FROM tasks WHERE task_id=?", (task_id,))
            if task and task[0]["status"] != "running":
                return
            yield ": keepalive\n\n"
            await __import__("asyncio").sleep(1)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
