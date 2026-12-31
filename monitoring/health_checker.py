"""Live service checks used by health endpoints and local diagnostics."""

import os
import sqlite3
from pathlib import Path

from mcp_client.remote_config import load_remote_server_configs


def _database_check(environ):
    if environ.get("DATABASE_URL"):
        try:
            import psycopg
            with psycopg.connect(environ["DATABASE_URL"], connect_timeout=3) as db:
                db.execute("SELECT 1")
            return {"status": "healthy", "backend": "postgres"}
        except Exception:
            return {"status": "unhealthy", "backend": "postgres", "error": "Database check failed."}
    if environ.get("VERCEL") == "1" or environ.get("AGENTX_ENV") == "production":
        return {"status": "unconfigured", "backend": "none"}
    path = Path(__file__).resolve().parents[1] / "database" / "agentx_execution.sqlite3"
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2) as db:
            db.execute("SELECT 1")
        return {"status": "healthy", "backend": "sqlite"}
    except sqlite3.Error:
        return {"status": "unhealthy", "backend": "sqlite", "error": "Database check failed."}


def _object_store_check(environ):
    backend = environ.get("AGENTX_STORAGE_BACKEND", "local").lower()
    if backend == "local" and (environ.get("VERCEL") == "1" or environ.get("AGENTX_ENV") == "production"):
        return {"status": "unconfigured", "backend": "local"}
    try:
        from services.storage_interface import create_storage
        storage = create_storage(environ=environ)
        healthy = storage.healthcheck()
        return {"status": "healthy" if healthy else "unhealthy", "backend": backend}
    except Exception:
        return {"status": "unhealthy", "backend": backend, "error": "Object storage check failed."}


async def check_health(*, environ=None, check_mcp=True):
    """Return statuses only after probing each configured service."""
    env = os.environ if environ is None else environ
    database = _database_check(env)
    storage = _object_store_check(env)
    remotes = []
    try:
        configs = load_remote_server_configs(include_disabled=False)
    except Exception:
        configs = []
        remotes.append({"server": "configuration", "status": "unhealthy",
                        "error": "Remote MCP configuration is invalid."})
    if check_mcp:
        from contextlib import AsyncExitStack
        from mcp_client.client import connect_remote_session
        for config in configs:
            if not config.enabled:
                continue
            try:
                async with AsyncExitStack() as stack:
                    async with __import__("asyncio").timeout(config.timeout_seconds + 5):
                        name, tools, session = await connect_remote_session(stack, config)
                        await session.send_ping()
                remotes.append({"server": name, "status": "healthy", "tool_count": len(tools)})
            except Exception:
                remotes.append({"server": config.display_name, "status": "unhealthy",
                                "error": "Remote MCP check failed."})
    overall = "healthy" if database["status"] == "healthy" and storage["status"] == "healthy" and all(
        item["status"] == "healthy" for item in remotes) else "degraded"
    if env.get("VERCEL") == "1" or env.get("AGENTX_ENV") == "production":
        if database["status"] != "healthy" or storage["status"] != "healthy":
            overall = "unhealthy"
    return {"status": overall, "services": {"database": database, "object_storage": storage,
                                            "remote_mcp": remotes}}
