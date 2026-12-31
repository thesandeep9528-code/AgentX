"""Durable task queue ports with SQLite local and PostgreSQL worker adapters."""

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from services.storage_interface import ROOT


class QueueNotConfigured(RuntimeError):
    pass


class SQLiteTaskQueue:
    """Persistent local queue. Each operation opens a connection for process safety."""
    production = False

    def __init__(self, path=None):
        self.path = Path(path or ROOT / "database" / "agentx_queue.sqlite3")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS queued_tasks(
                task_id TEXT PRIMARY KEY,idempotency_key TEXT NOT NULL UNIQUE,payload TEXT NOT NULL,
                status TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
                result TEXT,error TEXT,attempts INTEGER NOT NULL DEFAULT 0)""")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(str(self.path), timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def submit(self, payload, idempotency_key):
        task_id, now = str(uuid.uuid4()), self._now()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO queued_tasks(task_id,idempotency_key,payload,status,created_at,updated_at)
                          VALUES(?,?,?,'queued',?,?)""",
                       (task_id, idempotency_key, json.dumps(payload, default=str), now, now))
            row = db.execute("SELECT task_id FROM queued_tasks WHERE idempotency_key=?",
                             (idempotency_key,)).fetchone()
            db.commit()
        return row["task_id"]

    def claim(self):
        now = self._now()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT task_id FROM queued_tasks WHERE status='queued' ORDER BY created_at LIMIT 1").fetchone()
            if not row:
                db.commit()
                return None
            db.execute("UPDATE queued_tasks SET status='running',updated_at=?,attempts=attempts+1 WHERE task_id=? AND status='queued'",
                       (now, row["task_id"]))
            task = db.execute("SELECT * FROM queued_tasks WHERE task_id=?", (row["task_id"],)).fetchone()
            db.commit()
        return {**dict(task), "payload": json.loads(task["payload"])}

    def finish(self, task_id, result=None, error=None):
        status = "failed" if error else "completed"
        with self._db() as db:
            return db.execute("UPDATE queued_tasks SET status=?,result=?,error=?,updated_at=? WHERE task_id=? AND status='running'",
                (status, json.dumps(result, default=str) if result is not None else None, error,
                 self._now(), task_id)).rowcount == 1

    def get(self, task_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM queued_tasks WHERE task_id=?", (task_id,)).fetchone()
        if not row:
            return None
        item = dict(row)
        for key in ("payload", "result"):
            if item[key] is not None:
                item[key] = json.loads(item[key])
        return item

    def healthcheck(self):
        with self._db() as db:
            return db.execute("SELECT 1").fetchone()[0] == 1


class PostgresTaskQueue:
    """Durable multi-worker PostgreSQL queue using SKIP LOCKED claims."""
    production = True

    def __init__(self, database_url):
        if not database_url.startswith(("postgres://", "postgresql://")):
            raise QueueNotConfigured("DATABASE_URL must point to PostgreSQL.")
        self.database_url = database_url

    def _connect(self):
        try:
            import psycopg
        except ImportError:
            raise QueueNotConfigured("Install psycopg for the PostgreSQL task queue.") from None
        return psycopg.connect(self.database_url, connect_timeout=5)

    def submit(self, payload, idempotency_key):
        task_id = str(uuid.uuid4())
        with self._connect() as db:
            row = db.execute("""INSERT INTO agentx_tasks(task_id,idempotency_key,payload,status,created_at,updated_at)
                VALUES (%s,%s,%s::jsonb,'queued',now(),now())
                ON CONFLICT(idempotency_key) DO UPDATE SET idempotency_key=excluded.idempotency_key
                RETURNING task_id""", (task_id, idempotency_key, json.dumps(payload))).fetchone()
        return str(row[0])

    def claim(self, lease_seconds=120):
        with self._connect() as db:
            row = db.execute("""WITH candidate AS (
                SELECT task_id FROM agentx_tasks WHERE status='queued'
                OR (status='running' AND lease_until < now())
                ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
                UPDATE agentx_tasks t SET status='running',lease_until=now()+(%s * interval '1 second'),
                    attempts=attempts+1,updated_at=now()
                FROM candidate WHERE t.task_id=candidate.task_id
                RETURNING t.task_id,t.payload,t.attempts""", (lease_seconds,)).fetchone()
        return {"task_id": str(row[0]), "payload": row[1], "attempts": row[2]} if row else None

    def finish(self, task_id, result=None, error=None):
        status = "failed" if error else "completed"
        with self._connect() as db:
            row = db.execute("""UPDATE agentx_tasks SET status=%s,result=%s::jsonb,error=%s,
                lease_until=NULL,updated_at=now() WHERE task_id=%s AND status='running' RETURNING task_id""",
                (status, json.dumps(result) if result is not None else None, error, task_id)).fetchone()
        return row is not None

    def get(self, task_id):
        with self._connect() as db:
            row = db.execute("SELECT task_id,status,payload,result,error,attempts,created_at,updated_at FROM agentx_tasks WHERE task_id=%s",
                             (task_id,)).fetchone()
        if not row:
            return None
        return dict(zip(("task_id", "status", "payload", "result", "error", "attempts", "created_at", "updated_at"), row))

    def healthcheck(self):
        with self._connect() as db:
            return db.execute("SELECT 1").fetchone()[0] == 1


def create_task_queue(*, environ=None, local_path=None):
    env = os.environ if environ is None else environ
    backend = env.get("AGENTX_QUEUE_BACKEND", "").lower()
    production = env.get("VERCEL") == "1" or env.get("AGENTX_ENV") == "production"
    if backend == "postgres":
        return PostgresTaskQueue(env.get("DATABASE_URL", ""))
    if backend == "sqlite" and not production:
        return SQLiteTaskQueue(local_path or env.get("AGENTX_QUEUE_PATH"))
    if production:
        raise QueueNotConfigured("Production requires AGENTX_QUEUE_BACKEND=postgres.")
    if backend:
        raise QueueNotConfigured("Unknown task queue backend.")
    return SQLiteTaskQueue(local_path or env.get("AGENTX_QUEUE_PATH"))


class QueueWorker:
    """Worker loop adapter. The injected executor runs outside HTTP request scope."""
    def __init__(self, queue, execute):
        self.queue, self.execute = queue, execute

    async def run_once(self):
        import inspect
        task = self.queue.claim()
        if task is None:
            return False
        try:
            result = self.execute(task["payload"])
            if inspect.isawaitable(result):
                result = await result
            self.queue.finish(task["task_id"], result=result)
        except Exception:
            self.queue.finish(task["task_id"], error="Background task failed.")
        return True
