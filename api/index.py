"""Stateless API entrypoint; sessions and work state live in database adapters."""

import json
import logging
import os
import re
import time
import uuid
from collections import deque

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator

from config import load_settings, validate_production_settings
from monitoring.event_manager import redact
from monitoring.execution_logger import HistoryStore
from monitoring.health_checker import check_health
from security.auth import (EMAIL_PATTERN, SESSION_COOKIE, authenticate_request,
                           clear_session, create_session, hash_password, verify_password)
from security.permissions import require_owner
from services.document_processor import DocumentProcessingError, store_upload
from services.memory_store import get_memory_store
from services.storage_interface import create_storage
from services.task_queue import QueueNotConfigured, create_task_queue
from services.user_store import get_user_store

app = FastAPI(title="AgentX API", version="11")
_rate_windows = {}
request_logger = logging.getLogger("agentx.api")
load_settings()
_production_missing = validate_production_settings()
if _production_missing:
    raise RuntimeError("Missing production configuration: " + ", ".join(_production_missing))


class RequestBodyLimitMiddleware:
    """Count bytes as ASGI receives them, including requests without Content-Length."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        maximum = int(os.getenv("AGENTX_MAX_REQUEST_BYTES", str(24 * 1024 * 1024)))
        received = 0

        class TooLarge(Exception):
            pass

        async def counted_receive():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > maximum:
                    raise TooLarge
            return message

        try:
            await self.app(scope, counted_receive, send)
        except TooLarge:
            await JSONResponse({"detail": "Request is too large."}, status_code=413)(scope, receive, send)


app.add_middleware(RequestBodyLimitMiddleware)


def _bounded_env(name, default, minimum, maximum, *, integer=True):
    try:
        value = int(os.getenv(name, str(default))) if integer else float(os.getenv(name, str(default)))
        return value if minimum <= value <= maximum else default
    except (TypeError, ValueError):
        return default

allowed_origins = [origin.strip().rstrip("/") for origin in os.getenv("AGENTX_ALLOWED_ORIGINS", "").split(",")
                   if origin.strip()]
app.add_middleware(CORSMiddleware, allow_origins=allowed_origins,
                   allow_credentials=bool(allowed_origins), allow_methods=["GET", "POST", "DELETE"],
                   allow_headers=["Content-Type", "Authorization", "Idempotency-Key", "Last-Event-ID"])


class TaskSubmission(BaseModel):
    instruction: str = Field(min_length=1, max_length=20_000)
    context: dict = Field(default_factory=dict, max_length=100)

    @model_validator(mode="after")
    def validate_context_size(self):
        if len(json.dumps(self.context, default=str).encode("utf-8")) > 100_000:
            raise ValueError("Task context is too large.")
        if "_agentx_user_id" in self.context or "parent_task_id" in self.context:
            raise ValueError("Reserved task context field.")
        return self


class Credentials(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=1024)


class PublicUser(BaseModel):
    user_id: str
    email: str


class AuthResponse(BaseModel):
    user: PublicUser


class TaskAccepted(BaseModel):
    task_id: str
    status: str


class TaskHistoryResponse(BaseModel):
    tasks: list[dict]


class MemoryPreference(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    value: str = Field(min_length=1, max_length=2_000)


@app.exception_handler(RequestValidationError)
async def safe_validation_error(request, exc):
    # Pydantic validation errors can echo submitted passwords and private context.
    return JSONResponse({"detail": "Request validation failed."}, status_code=422)


def _rate_limit(request, bucket="api", limit=30):
    """Per-process guard; configure an edge/API gateway limiter for Vercel scale."""
    key = (bucket, request.client.host if request.client else "unknown")
    now = time.monotonic()
    entries = _rate_windows.setdefault(key, deque())
    while entries and now - entries[0] > 60:
        entries.popleft()
    if len(entries) >= limit:
        raise HTTPException(429, "Request rate limit exceeded.")
    entries.append(now)
    for stale in [item for item, values in _rate_windows.items() if not values or now - values[-1] > 120]:
        _rate_windows.pop(stale, None)


def _check_origin(request):
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") not in allowed_origins:
        raise HTTPException(403, "Origin is not allowed.")


def _set_session(response, token, max_age):
    production = os.getenv("VERCEL") == "1" or os.getenv("AGENTX_ENV") == "production"
    response.set_cookie(SESSION_COOKIE, token, max_age=max_age, httponly=True,
                        secure=production, samesite="none" if production else "lax", path="/")


@app.middleware("http")
async def request_controls(request: Request, call_next):
    request_id = request.headers.get("x-request-id", "")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{8,80}", request_id):
        request_id = str(uuid.uuid4())
    try:
        content_length = int(request.headers.get("content-length", "0"))
    except ValueError:
        return JSONResponse({"detail": "Invalid Content-Length."}, status_code=400)
    maximum = _bounded_env("AGENTX_MAX_REQUEST_BYTES", 24 * 1024 * 1024, 1024, 100 * 1024 * 1024)
    if content_length < 0:
        return JSONResponse({"detail": "Invalid Content-Length."}, status_code=400)
    if content_length > maximum:
        return JSONResponse({"detail": "Request is too large."}, status_code=413,
                            headers={"X-Request-ID": request_id})
    started = time.monotonic()
    status = 500
    try:
        import asyncio
        async with asyncio.timeout(_bounded_env("AGENTX_API_TIMEOUT_SECONDS", 30, 1, 120, integer=False)):
            response = await call_next(request)
            status = response.status_code
    except TimeoutError:
        response = JSONResponse({"detail": "Request timed out."}, status_code=504)
        status = 504
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Cache-Control"] = "no-store"
    request_logger.info("api_request", extra={"request_id": request_id, "method": request.method,
        "route": request.url.path, "status": status,
        "duration_ms": round((time.monotonic() - started) * 1000, 2)})
    return response


def current_user(request: Request):
    try:
        return authenticate_request(request, get_user_store())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Session service is unavailable.") from None


@app.get("/api/health")
async def health():
    result = await check_health()
    return JSONResponse(result, status_code=200 if result.get("status") == "healthy" else 503)


@app.post("/api/auth/register", status_code=201, response_model=AuthResponse)
async def register(credentials: Credentials, request: Request, response: Response):
    _check_origin(request)
    _rate_limit(request, "register", 5)
    email = credentials.email.strip().casefold()
    if not EMAIL_PATTERN.fullmatch(email):
        raise HTTPException(400, "Invalid email or password.")
    try:
        password_hash = hash_password(credentials.password)
        user = get_user_store().create_user(email, password_hash)
        token, max_age = create_session(user["user_id"], get_user_store())
    except ValueError:
        raise HTTPException(400, "Invalid email or password.") from None
    except Exception:
        raise HTTPException(409, "Account could not be created.") from None
    _set_session(response, token, max_age)
    return {"user": {"user_id": user["user_id"], "email": user["email"]}}


@app.post("/api/auth/login", response_model=AuthResponse)
async def login(credentials: Credentials, request: Request, response: Response):
    _check_origin(request)
    _rate_limit(request, "login", 10)
    email = credentials.email.strip().casefold()
    try:
        store = get_user_store()
        user = store.by_email(email) if EMAIL_PATTERN.fullmatch(email) else None
        valid = verify_password(credentials.password, user["password_hash"]) if user else False
        if not valid:
            raise HTTPException(401, "Invalid email or password.")
        token, max_age = create_session(user["user_id"], store)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Authentication service is unavailable.") from None
    _set_session(response, token, max_age)
    return {"user": {"user_id": user["user_id"], "email": user["email"]}}


@app.post("/api/auth/logout", status_code=204)
async def logout(request: Request, response: Response, user: dict = Depends(current_user)):
    _check_origin(request)
    try:
        clear_session(request, get_user_store())
    except Exception:
        raise HTTPException(503, "Session service is unavailable.") from None
    response.status_code = 204
    production = os.getenv("VERCEL") == "1" or os.getenv("AGENTX_ENV") == "production"
    response.delete_cookie(SESSION_COOKIE, httponly=True,
                          secure=production, samesite="none" if production else "lax", path="/")
    return response


@app.get("/api/auth/me", response_model=AuthResponse)
async def whoami(user: dict = Depends(current_user)):
    return {"user": {"user_id": user["user_id"], "email": user["email"]}}


@app.post("/api/tasks", status_code=202, response_model=TaskAccepted)
async def submit_task(body: TaskSubmission, request: Request,
                      idempotency_key: str | None = Header(default=None),
                      user: dict = Depends(current_user)):
    _check_origin(request)
    _rate_limit(request, "tasks", 30)
    if not idempotency_key or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", idempotency_key):
        raise HTTPException(400, "A valid Idempotency-Key header is required.")
    owner_id = user["user_id"]
    try:
        task_id = create_task_queue().submit({"instruction": body.instruction,
            "context": {**body.context, "_agentx_user_id": owner_id}}, owner_id + ":" + idempotency_key,
            owner_id=owner_id)
    except QueueNotConfigured as exc:
        raise HTTPException(503, str(exc)) from None
    except Exception:
        raise HTTPException(503, "Task queue is unavailable.") from None
    return {"task_id": task_id, "status": "queued"}


@app.get("/api/tasks/{task_id}")
async def task_status(task_id: str, user: dict = Depends(current_user)):
    if not re.fullmatch(r"[A-Za-z0-9-]{1,80}", task_id):
        raise HTTPException(404, "Task not found.")
    try:
        result = create_task_queue().get(task_id, owner_id=user["user_id"])
    except Exception:
        raise HTTPException(503, "Task queue is unavailable.") from None
    if result is None:
        raise HTTPException(404, "Task not found.")
    result.pop("payload", None)
    result.pop("owner_id", None)
    return redact(result, bounded=True)


@app.get("/api/tasks", response_model=TaskHistoryResponse)
async def task_history(user: dict = Depends(current_user), limit: int = 50):
    if not 1 <= limit <= 100:
        raise HTTPException(400, "Limit must be between 1 and 100.")
    try:
        items = create_task_queue().list_for_user(user["user_id"], limit=limit)
    except Exception:
        raise HTTPException(503, "Task queue is unavailable.") from None
    return {"tasks": redact(items, bounded=True)}


@app.get("/api/memory")
async def read_memory(user: dict = Depends(current_user)):
    try:
        entries = get_memory_store().list_entries(user["user_id"], limit=200)
    except Exception:
        raise HTTPException(503, "Memory storage is unavailable.") from None
    return {"memory": redact(entries, bounded=True)}


@app.put("/api/memory/preferences", status_code=200)
async def save_memory_preference(body: MemoryPreference, request: Request,
                                 user: dict = Depends(current_user)):
    _check_origin(request)
    try:
        get_memory_store().set_preference(user["user_id"], body.key, body.value)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception:
        raise HTTPException(503, "Memory storage is unavailable.") from None
    return {"saved": True}


@app.delete("/api/memory")
async def clear_memory(request: Request, user: dict = Depends(current_user)):
    _check_origin(request)
    try:
        deleted = get_memory_store().clear(user["user_id"])
    except Exception:
        raise HTTPException(503, "Memory storage is unavailable.") from None
    return {"cleared": True, "deleted_entries": deleted}


@app.post("/api/tasks/{task_id}/documents", status_code=201)
async def upload_document(task_id: str, file: UploadFile, request: Request,
                          user: dict = Depends(current_user)):
    _check_origin(request)
    _rate_limit(request, "upload", 10)
    try:
        task = create_task_queue().get(task_id, owner_id=user["user_id"])
        if task is None:
            raise HTTPException(404, "Task not found.")
        max_bytes = load_settings().max_document_size_mb * 1024 * 1024
        if file.size is not None and file.size > max_bytes:
            raise HTTPException(413, "Uploaded file is too large.")
        raw = await file.read(max_bytes + 1)
        if not raw or len(raw) > max_bytes:
            raise HTTPException(413, "Uploaded file is too large or empty.")
        descriptor = store_upload(task_id, file.filename or "", raw, owner_id=user["user_id"])
        return descriptor
    except HTTPException:
        raise
    except DocumentProcessingError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception:
        raise HTTPException(503, "Document storage is unavailable.") from None
    finally:
        await file.close()


@app.get("/api/files/{namespace}/{key:path}")
async def get_file(namespace: str, key: str, user: dict = Depends(current_user)):
    pieces = key.split("/", 1)
    if namespace != "reports" or len(pieces) != 2:
        raise HTTPException(404, "File not found.")
    require_owner(user, pieces[0])
    try:
        storage = create_storage()
        presign = getattr(storage.objects if hasattr(storage, "objects") else storage, "presign_get", None)
        if presign:
            return {"download_url": presign(namespace, key, expires_in=300), "expires_in": 300}
        item = storage.get(namespace, key)
        if item is None:
            raise HTTPException(404, "File not found.")
    except HTTPException:
        raise
    except (FileNotFoundError, ValueError, RuntimeError):
        raise HTTPException(404, "File not found.") from None
    except Exception:
        raise HTTPException(503, "File storage is unavailable.") from None
    filename = key.rsplit("/", 1)[-1].replace('"', "")
    return Response(item[0], media_type=item[1],
                    headers={"Content-Disposition": f'attachment; filename="{filename}"',
                             "X-Content-Type-Options": "nosniff"})


@app.get("/api/tasks/{task_id}/events")
async def task_events(task_id: str, request: Request,
                      last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
                      user: dict = Depends(current_user)):
    try:
        owned = create_task_queue().get(task_id, owner_id=user["user_id"])
    except Exception:
        raise HTTPException(503, "Task queue is unavailable.") from None
    if owned is None:
        raise HTTPException(404, "Task not found.")
    if os.getenv("VERCEL") == "1" or os.getenv("AGENTX_ENV") == "production":
        raise HTTPException(503, "Production event streaming needs the shared PostgreSQL event repository.")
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
            rows = history.query("SELECT rowid,event_json FROM event_journal WHERE task_id=? AND rowid>? ORDER BY rowid LIMIT 100",
                                 (task_id, cursor))
            for row in rows:
                cursor = row["rowid"]
                event = redact(json.loads(row["event_json"]), bounded=True)
                yield f"id: {cursor}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            if rows:
                continue
            yield ": keepalive\n\n"
            await __import__("asyncio").sleep(1)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                      "X-Content-Type-Options": "nosniff"})
