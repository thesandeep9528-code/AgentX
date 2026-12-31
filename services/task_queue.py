"""Durable task queue ports with SQLite local and PostgreSQL worker adapters."""

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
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
                result TEXT,error TEXT,attempts INTEGER NOT NULL DEFAULT 0,owner_id TEXT,lease_until TEXT)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(queued_tasks)")}
            if "owner_id" not in columns:
                db.execute("ALTER TABLE queued_tasks ADD COLUMN owner_id TEXT")
            if "lease_until" not in columns:
                db.execute("ALTER TABLE queued_tasks ADD COLUMN lease_until TEXT")
            db.execute("""UPDATE queued_tasks SET lease_until='1970-01-01T00:00:00+00:00'
                WHERE status='running' AND lease_until IS NULL""")
            db.execute("CREATE INDEX IF NOT EXISTS queued_tasks_owner_idx ON queued_tasks(owner_id,created_at)")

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

    def submit(self, payload, idempotency_key, owner_id=None):
        task_id, now = str(uuid.uuid4()), self._now()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO queued_tasks(task_id,idempotency_key,payload,status,created_at,updated_at,owner_id)
                          VALUES(?,?,?,'queued',?,?,?)""",
                       (task_id, idempotency_key, json.dumps(payload, default=str), now, now, owner_id))
            row = db.execute("SELECT task_id FROM queued_tasks WHERE idempotency_key=?",
                             (idempotency_key,)).fetchone()
            db.commit()
        return row["task_id"]

    def claim(self, lease_seconds=1800, max_attempts=3):
        now = self._now()
        lease_until = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + lease_seconds,
                                             timezone.utc).isoformat()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE queued_tasks SET status='failed',
                error='Worker lease expired; execution outcome requires review',updated_at=?,lease_until=NULL
                WHERE status='running' AND lease_until<=?""", (now, now))
            row = db.execute("""SELECT task_id FROM queued_tasks WHERE attempts<? AND status='queued'
                ORDER BY created_at LIMIT 1""", (max_attempts,)).fetchone()
            if not row:
                db.commit()
                return None
            db.execute("UPDATE queued_tasks SET status='running',updated_at=?,lease_until=?,attempts=attempts+1 WHERE task_id=?",
                       (now, lease_until, row["task_id"]))
            task = db.execute("SELECT * FROM queued_tasks WHERE task_id=?", (row["task_id"],)).fetchone()
            db.commit()
        return {**dict(task), "payload": json.loads(task["payload"])}

    def renew(self, task_id, lease_seconds=1800, expected_attempt=None):
        now = self._now()
        lease_until = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + lease_seconds,
                                             timezone.utc).isoformat()
        with self._db() as db:
            clause = " AND attempts=?" if expected_attempt is not None else ""
            args = (lease_until, now, task_id, expected_attempt) if expected_attempt is not None else (lease_until, now, task_id)
            return db.execute("UPDATE queued_tasks SET lease_until=?,updated_at=? WHERE task_id=? AND status='running'" + clause,
                              args).rowcount == 1

    def finish(self, task_id, result=None, error=None, expected_attempt=None):
        status = "failed" if error else "completed"
        with self._db() as db:
            clause = " AND attempts=?" if expected_attempt is not None else ""
            args = (status, json.dumps(result, default=str) if result is not None else None, error,
                    self._now(), task_id, expected_attempt) if expected_attempt is not None else (
                        status, json.dumps(result, default=str) if result is not None else None,
                        error, self._now(), task_id)
            return db.execute("UPDATE queued_tasks SET status=?,result=?,error=?,updated_at=?,lease_until=NULL WHERE task_id=? AND status='running'" + clause,
                              args).rowcount == 1

    def get(self, task_id, owner_id=None):
        with self._db() as db:
            row = db.execute("SELECT * FROM queued_tasks WHERE task_id=? AND (? IS NULL OR owner_id=?)",
                             (task_id, owner_id, owner_id)).fetchone()
        if not row:
            return None
        item = dict(row)
        for key in ("payload", "result"):
            if item[key] is not None:
                item[key] = json.loads(item[key])
        return item

    def list_for_user(self, owner_id, limit=100):
        with self._db() as db:
            rows = db.execute("""SELECT task_id,status,created_at,updated_at,attempts,error
                FROM queued_tasks WHERE owner_id=? ORDER BY created_at DESC LIMIT ?""",
                              (owner_id, limit)).fetchall()
        return [dict(row) for row in rows]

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
        try:
            from psycopg_pool import ConnectionPool
        except ImportError:
            raise QueueNotConfigured("Install psycopg_pool for the PostgreSQL task queue.") from None
        self.pool = ConnectionPool(database_url, min_size=0, max_size=4, timeout=5,
                                   kwargs={"connect_timeout": 5}, open=False)
        self.pool.open(wait=False)

    @contextmanager
    def _connect(self):
        with self.pool.connection() as db:
            yield db

    def submit(self, payload, idempotency_key, owner_id=None):
        task_id = str(uuid.uuid4())
        with self._connect() as db:
            row = db.execute("""INSERT INTO agentx_tasks(task_id,idempotency_key,payload,status,created_at,updated_at,owner_id)
                VALUES (%s,%s,%s::jsonb,'queued',now(),now(),%s)
                ON CONFLICT(idempotency_key) DO UPDATE SET idempotency_key=excluded.idempotency_key
                RETURNING task_id""", (task_id, idempotency_key, json.dumps(payload), owner_id)).fetchone()
        return str(row[0])

    def claim(self, lease_seconds=1800, max_attempts=3):
        with self._connect() as db:
            db.execute("""UPDATE agentx_tasks SET status='failed',
                error='Worker lease expired; execution outcome requires review',lease_until=NULL,updated_at=now()
                WHERE status='running' AND lease_until < now()""")
            row = db.execute("""WITH candidate AS (
                SELECT task_id FROM agentx_tasks WHERE attempts < %s AND status='queued'
                ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
                UPDATE agentx_tasks t SET status='running',lease_until=now()+(%s * interval '1 second'),
                    attempts=attempts+1,updated_at=now()
                FROM candidate WHERE t.task_id=candidate.task_id
                RETURNING t.task_id,t.payload,t.attempts,t.owner_id""", (max_attempts, lease_seconds)).fetchone()
        return {"task_id": str(row[0]), "payload": row[1], "attempts": row[2],
                "owner_id": str(row[3]) if row[3] else None} if row else None

    def renew(self, task_id, lease_seconds=1800, expected_attempt=None):
        with self._connect() as db:
            attempt_clause = " AND attempts=%s" if expected_attempt is not None else ""
            args = (lease_seconds, task_id, expected_attempt) if expected_attempt is not None else (lease_seconds, task_id)
            row = db.execute("""UPDATE agentx_tasks SET lease_until=now()+(%s * interval '1 second'),updated_at=now()
                WHERE task_id=%s AND status='running'""" + attempt_clause + " RETURNING task_id", args).fetchone()
        return row is not None

    def finish(self, task_id, result=None, error=None, expected_attempt=None):
        status = "failed" if error else "completed"
        with self._connect() as db:
            attempt_clause = " AND attempts=%s" if expected_attempt is not None else ""
            args = (status, json.dumps(result) if result is not None else None, error, task_id, expected_attempt) \
                if expected_attempt is not None else (status, json.dumps(result) if result is not None else None, error, task_id)
            row = db.execute("""UPDATE agentx_tasks SET status=%s,result=%s::jsonb,error=%s,
                lease_until=NULL,updated_at=now() WHERE task_id=%s AND status='running'""" + attempt_clause + " RETURNING task_id",
                args).fetchone()
        return row is not None

    def get(self, task_id, owner_id=None):
        owner_clause = " AND owner_id=%s" if owner_id else ""
        with self._connect() as db:
            row = db.execute("SELECT task_id,status,payload,result,error,attempts,created_at,updated_at FROM agentx_tasks WHERE task_id=%s" + owner_clause,
                             (task_id, owner_id) if owner_id else (task_id,)).fetchone()
        if not row:
            return None
        return dict(zip(("task_id", "status", "payload", "result", "error", "attempts", "created_at", "updated_at"), row))

    def list_for_user(self, owner_id, limit=100):
        with self._connect() as db:
            rows = db.execute("""SELECT task_id,status,created_at,updated_at,attempts,error
                FROM agentx_tasks WHERE owner_id=%s ORDER BY created_at DESC LIMIT %s""",
                              (owner_id, limit)).fetchall()
        return [dict(zip(("task_id", "status", "created_at", "updated_at", "attempts", "error"), row))
                for row in rows]

    def healthcheck(self):
        with self._connect() as db:
            return db.execute("SELECT 1").fetchone()[0] == 1


def create_task_queue(*, environ=None, local_path=None):
    env = os.environ if environ is None else environ
    backend = env.get("AGENTX_QUEUE_BACKEND", "").lower()
    production = env.get("VERCEL") == "1" or env.get("AGENTX_ENV") == "production"
    if backend == "postgres":
        return _postgres_queue(env.get("DATABASE_URL", ""))
    if backend == "sqlite" and not production:
        return SQLiteTaskQueue(local_path or env.get("AGENTX_QUEUE_PATH"))
    if production:
        raise QueueNotConfigured("Production requires AGENTX_QUEUE_BACKEND=postgres.")
    if backend:
        raise QueueNotConfigured("Unknown task queue backend.")
    return SQLiteTaskQueue(local_path or env.get("AGENTX_QUEUE_PATH"))


@lru_cache(maxsize=8)
def _postgres_queue(database_url):
    """Reuse a small pool in warm processes; task state remains in PostgreSQL."""
    return PostgresTaskQueue(database_url)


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
