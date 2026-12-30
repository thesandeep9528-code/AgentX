"""Durable application jobs and explicit approval decisions."""

import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager

from monitoring.event_manager import redact, utc_now
from monitoring.execution_logger import DEFAULT_DB


def serialize(value):
    return json.dumps(redact(value, bounded=False), ensure_ascii=False, default=str)


class ApplicationStore:
    def __init__(self, path=DEFAULT_DB):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS app_jobs (
                    job_id TEXT PRIMARY KEY, instruction TEXT NOT NULL, parent_id TEXT,
                    context TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, heartbeat REAL, result TEXT, error TEXT
                );
                CREATE TABLE IF NOT EXISTS action_approvals (
                    approval_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, step_id TEXT NOT NULL,
                    server_name TEXT NOT NULL, tool_name TEXT NOT NULL, arguments TEXT NOT NULL,
                    argument_digest TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                    expires_at REAL NOT NULL, decided_at TEXT
                );
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(str(self.path), timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create_job(self, instruction, parent_id=None, context=None, task_id=None):
        job_id = task_id or str(uuid.uuid4())
        if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", job_id):
            raise ValueError("Invalid task ID.")
        now = utc_now()
        with self.connection() as db:
            db.execute("""INSERT INTO app_jobs
                (job_id,instruction,parent_id,context,status,created_at,updated_at)
                VALUES (?,?,?,?, 'queued',?,?)""",
                (job_id, redact(instruction, bounded=False), parent_id, serialize(context), now, now))
        return job_id

    def job(self, job_id):
        with self.connection() as db:
            row = db.execute("SELECT * FROM app_jobs WHERE job_id=?", (job_id,)).fetchone()
        return self.decode(row) if row else None

    def jobs(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT job_id,instruction,parent_id,status,created_at,updated_at,heartbeat FROM app_jobs ORDER BY created_at DESC LIMIT 200")]

    @staticmethod
    def decode(row):
        result = dict(row)
        for key in ("context", "result"):
            if result.get(key):
                result[key] = json.loads(result[key])
        return result

    def claim(self, job_id):
        with self.connection() as db:
            return db.execute("""UPDATE app_jobs SET status='running', heartbeat=?, updated_at=?
                WHERE job_id=? AND status='queued'""", (time.time(), utc_now(), job_id)).rowcount == 1

    def heartbeat(self, job_id):
        with self.connection() as db:
            db.execute("UPDATE app_jobs SET heartbeat=? WHERE job_id=?", (time.time(), job_id))

    def status(self, job_id, status):
        with self.connection() as db:
            db.execute("UPDATE app_jobs SET status=?, updated_at=? WHERE job_id=?", (status, utc_now(), job_id))

    def finish(self, job_id, status, result=None, error=None):
        with self.connection() as db:
            db.execute("UPDATE app_jobs SET status=?, result=?, error=?, updated_at=? WHERE job_id=?",
                       (status, serialize(result), redact(error, bounded=False), utc_now(), job_id))

    def request_approval(self, job_id, step_id, server, tool, arguments, digest, ttl=900):
        approval_id = str(uuid.uuid4())
        with self.connection() as db:
            db.execute("""INSERT INTO action_approvals VALUES (?,?,?,?,?,?,?,'pending',?,?,NULL)""",
                (approval_id, job_id, step_id, server, tool, serialize(arguments), digest, utc_now(), time.time() + ttl))
        return approval_id

    def approval(self, approval_id):
        with self.connection() as db:
            row = db.execute("SELECT * FROM action_approvals WHERE approval_id=?", (approval_id,)).fetchone()
            return dict(row) if row else None

    def approvals(self, job_id):
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM action_approvals WHERE job_id=? ORDER BY created_at", (job_id,))]

    def decide(self, approval_id, approved):
        with self.connection() as db:
            return db.execute("""UPDATE action_approvals SET status=?, decided_at=?
                WHERE approval_id=? AND status='pending' AND expires_at>?""",
                ("approved" if approved else "rejected", utc_now(), approval_id, time.time())).rowcount == 1

    def expire(self, approval_id):
        with self.connection() as db:
            db.execute("""UPDATE action_approvals SET status='expired', decided_at=?
                WHERE approval_id=? AND status='pending' AND expires_at<=?""", (utc_now(), approval_id, time.time()))
