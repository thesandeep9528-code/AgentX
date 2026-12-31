"""Small owner-scoped conversation and task memory repository.

Production uses the existing PostgreSQL DATABASE_URL. Local development uses a
separate SQLite file so memory survives process and application restarts.
"""

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from monitoring.event_manager import redact

ROOT = Path(__file__).resolve().parents[1]
KEY_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,79}$")


class MemoryStore:
    def __init__(self, *, environ=None, local_path=None):
        env = os.environ if environ is None else environ
        production = env.get("VERCEL") == "1" or env.get("AGENTX_ENV") == "production"
        self.backend = "postgres" if production else "sqlite"
        if self.backend == "postgres":
            self.database_url = env.get("DATABASE_URL", "")
            if not self.database_url.startswith(("postgres://", "postgresql://")):
                raise RuntimeError("Production user memory requires PostgreSQL.")
            try:
                from psycopg_pool import ConnectionPool
            except ImportError:
                raise RuntimeError("Install psycopg_pool for production memory.") from None
            self.pool = ConnectionPool(self.database_url, min_size=0, max_size=4,
                                       timeout=5, kwargs={"connect_timeout": 5}, open=False)
            self.pool.open(wait=False)
        else:
            self.path = Path(local_path or env.get("AGENTX_MEMORY_DB") or
                             ROOT / "database" / "agentx_memory.sqlite3")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._connection() as db:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS agentx_memory (
                        memory_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                        kind TEXT NOT NULL CHECK(kind IN ('conversation','preference','task_summary')),
                        memory_key TEXT, content TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE INDEX IF NOT EXISTS agentx_memory_owner_idx
                        ON agentx_memory(owner_id, kind, created_at);
                    CREATE UNIQUE INDEX IF NOT EXISTS agentx_memory_key_idx
                        ON agentx_memory(owner_id, kind, memory_key)
                        WHERE memory_key IS NOT NULL;
                """)

    @contextmanager
    def _connection(self):
        if self.backend == "postgres":
            with self.pool.connection() as db:
                yield db
            return
        db = sqlite3.connect(str(self.path), timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _owner(owner_id):
        if not isinstance(owner_id, str) or not owner_id or len(owner_id) > 128:
            raise ValueError("A valid memory owner is required.")
        return owner_id

    @staticmethod
    def _json(value):
        safe = redact(value, bounded=False)
        encoded = json.dumps(safe, ensure_ascii=False, default=str, allow_nan=False)
        if len(encoded) > 20_000:
            encoded = json.dumps({"truncated": True, "excerpt": encoded[:19_000]}, ensure_ascii=False)
        return encoded

    def _insert(self, owner_id, kind, memory_key, content):
        owner_id = self._owner(owner_id)
        memory_id = str(uuid.uuid4())
        encoded = self._json(content)
        with self._connection() as db:
            if self.backend == "postgres":
                db.execute("""INSERT INTO agentx_memory
                    (memory_id,owner_id,kind,memory_key,content) VALUES (%s,%s::uuid,%s,%s,%s)
                    ON CONFLICT (owner_id,kind,memory_key) WHERE memory_key IS NOT NULL
                    DO UPDATE SET content=excluded.content, updated_at=now()""",
                    (memory_id, owner_id, kind, memory_key, encoded))
            else:
                db.execute("""INSERT INTO agentx_memory(memory_id,owner_id,kind,memory_key,content)
                    VALUES (?,?,?,?,?) ON CONFLICT(owner_id,kind,memory_key)
                    WHERE memory_key IS NOT NULL DO UPDATE SET content=excluded.content,
                    updated_at=CURRENT_TIMESTAMP""",
                    (memory_id, owner_id, kind, memory_key, encoded))

    def append_conversation(self, owner_id, role, content, task_id=None):
        if role not in ("user", "assistant") or not isinstance(content, str):
            raise ValueError("Conversation role or content is invalid.")
        self._insert(owner_id, "conversation", str(uuid.uuid4()),
                     {"role": role, "content": content[:16_000], "task_id": task_id})

    def set_preference(self, owner_id, key, value):
        if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
            raise ValueError("Preference keys may contain letters, numbers, dots, underscores, and hyphens.")
        if not isinstance(value, str) or not value.strip() or len(value) > 2_000:
            raise ValueError("Preference values must contain 1–2,000 characters.")
        self._insert(owner_id, "preference", key, {"key": key, "value": value.strip()})

    def save_task_summary(self, owner_id, task_id, objective, summary, status):
        if status != "completed" or not isinstance(task_id, str):
            return
        self._insert(owner_id, "task_summary", task_id,
                     {"task_id": task_id, "objective": str(objective)[:2_000],
                      "summary": str(summary)[:4_000], "status": status})

    def list_entries(self, owner_id, limit=100):
        owner_id = self._owner(owner_id)
        limit = max(1, min(int(limit), 200))
        with self._connection() as db:
            if self.backend == "postgres":
                rows = db.execute("""SELECT memory_id,kind,memory_key,content,created_at,updated_at
                    FROM agentx_memory WHERE owner_id=%s::uuid
                    ORDER BY updated_at DESC LIMIT %s""", (owner_id, limit)).fetchall()
                values = [dict(zip(("memory_id", "kind", "memory_key", "content", "created_at", "updated_at"), row))
                          for row in rows]
            else:
                values = [dict(row) for row in db.execute("""SELECT memory_id,kind,memory_key,content,
                    created_at,updated_at FROM agentx_memory WHERE owner_id=?
                    ORDER BY updated_at DESC LIMIT ?""", (owner_id, limit))]
        for item in values:
            item["content"] = json.loads(item["content"])
        return values

    def retrieve_context(self, owner_id, query, *, conversation_limit=8, task_limit=5):
        entries = self.list_entries(owner_id, limit=200)
        preferences = {x["content"]["key"]: x["content"]["value"]
                       for x in entries if x["kind"] == "preference"}
        conversations = [x["content"] for x in entries if x["kind"] == "conversation"]
        conversations.reverse()
        words = {word.casefold() for word in re.findall(r"[A-Za-z0-9]{3,}", query or "")}
        tasks = [x["content"] for x in entries if x["kind"] == "task_summary"]
        def rank(task):
            text = (task.get("objective", "") + " " + task.get("summary", "")).casefold()
            return sum(word in text for word in words)
        tasks.sort(key=rank, reverse=True)
        return {"preferences": preferences,
                "recent_conversation": conversations[-max(0, min(conversation_limit, 20)):],
                "relevant_completed_tasks": tasks[:max(0, min(task_limit, 20))]}

    def clear(self, owner_id):
        owner_id = self._owner(owner_id)
        with self._connection() as db:
            if self.backend == "postgres":
                cursor = db.execute("DELETE FROM agentx_memory WHERE owner_id=%s::uuid", (owner_id,))
            else:
                cursor = db.execute("DELETE FROM agentx_memory WHERE owner_id=?", (owner_id,))
            return cursor.rowcount

    def close(self):
        if self.backend == "postgres":
            self.pool.close()


@lru_cache(maxsize=4)
def get_memory_store():
    return MemoryStore()
