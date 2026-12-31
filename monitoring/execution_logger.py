"""Persist execution state and actual MCP invocation records in SQLite."""

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from .event_manager import monitoring_warning, redact, utc_now

DEFAULT_DB = Path(__file__).resolve().parents[1] / "database" / "agentx_execution.sqlite3"


def encode(value):
    return json.dumps(redact(value, bounded=False), ensure_ascii=False, default=str) if value is not None else None


def elapsed(start, end):
    try:
        return max(0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    except (ValueError, TypeError):
        return None


class ExecutionLogger:
    def __init__(self, path=DEFAULT_DB):
        if os.getenv("VERCEL") == "1" or os.getenv("AGENTX_ENV") == "production":
            raise RuntimeError("SQLite execution history is local-only; configure the shared production event store.")
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY, objective TEXT, status TEXT,
                started_at TEXT, completed_at TEXT, error_message TEXT
            );
            CREATE TABLE IF NOT EXISTS steps (
                task_id TEXT, step_id TEXT, tool_name TEXT, server_name TEXT,
                input_arguments TEXT, output_result TEXT, execution_status TEXT,
                start_time TEXT, completion_time TEXT, execution_duration REAL,
                error_message TEXT, PRIMARY KEY (task_id, step_id)
            );
            CREATE TABLE IF NOT EXISTS invocations (
                invocation_id TEXT PRIMARY KEY, task_id TEXT, step_id TEXT,
                tool_name TEXT, server_name TEXT, attempt INTEGER,
                input_arguments TEXT, output_result TEXT, execution_status TEXT,
                start_time TEXT, completion_time TEXT, execution_duration REAL,
                error_message TEXT
            );
            CREATE TABLE IF NOT EXISTS event_journal (
                event_id TEXT PRIMARY KEY, task_id TEXT, timestamp TEXT,
                event_type TEXT, event_json TEXT
            );
            CREATE INDEX IF NOT EXISTS event_task_idx ON event_journal(task_id, timestamp);
            CREATE TABLE IF NOT EXISTS server_connections (
                connection_id TEXT PRIMARY KEY, server_name TEXT, module TEXT,
                status TEXT, tools TEXT, last_interaction TEXT, error_message TEXT,
                updated_at TEXT
            );
        """)
        for table, columns in {
            "tasks": {"summary": "TEXT", "duration": "REAL"},
            "steps": {"depends_on": "TEXT"},
        }.items():
            existing = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
            for column, kind in columns.items():
                if column not in existing:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        self.db.commit()

    def close(self):
        self.db.close()

    def task_start(self, task_id, objective):
        with self.db:
            self.db.execute("INSERT INTO tasks (task_id, objective, status, started_at) VALUES (?, ?, ?, ?)",
                            (task_id, redact(objective, bounded=False), "running", utc_now()))

    def task_finish(self, task_id, status, error=None, summary=None):
        with self.db:
            row = self.db.execute("SELECT started_at FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            finished = utc_now()
            duration = elapsed(row[0], finished) if row else None
            self.db.execute("UPDATE tasks SET status=?, completed_at=?, error_message=?, summary=?, duration=? WHERE task_id=?",
                            (status, finished, redact(error, bounded=False), redact(summary, bounded=False), duration, task_id))

    def step(self, state):
        from services.research_storage import compact_output
        with self.db:
            self.db.execute("""INSERT OR REPLACE INTO steps
                (task_id, step_id, tool_name, server_name, input_arguments, output_result,
                 execution_status, start_time, completion_time, execution_duration, error_message, depends_on)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (state["task_id"], state["step_id"], state["tool_name"], state["server_name"],
                 encode(state["input_arguments"]), encode(compact_output(state["output_result"])),
                 state["execution_status"], state["start_time"], state["completion_time"],
                 state["execution_duration"], redact(state["error_message"], bounded=False),
                 encode(state.get("depends_on", []))))

    def invocation_start(self, invocation_id, state, attempt):
        with self.db:
            self.db.execute("""INSERT INTO invocations VALUES
                (?, ?, ?, ?, ?, ?, ?, NULL, 'running', ?, NULL, NULL, NULL)""",
                (invocation_id, state["task_id"], state["step_id"], state["tool_name"],
                 state["server_name"], attempt, encode(state["input_arguments"]), utc_now()))

    def invocation_finish(self, invocation_id, status, output, duration, error):
        from services.research_storage import compact_output
        with self.db:
            self.db.execute("""UPDATE invocations SET output_result=?, execution_status=?,
                completion_time=?, execution_duration=?, error_message=? WHERE invocation_id=?""",
                (encode(compact_output(output)), status, utc_now(), duration, redact(error, bounded=False), invocation_id))

    def record_event(self, event):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO event_journal VALUES (?, ?, ?, ?, ?)",
                (event["event_id"], event["task_id"], event["timestamp"], event["event_type"], encode(event)))
            if event["event_type"].startswith("server."):
                data = event["data"]
                if data.get("connection_id"):
                    self.db.execute("""INSERT INTO server_connections
                        (connection_id, server_name, module, status, tools, last_interaction, error_message, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(connection_id) DO UPDATE SET
                        server_name=excluded.server_name, module=excluded.module, status=excluded.status,
                        tools=COALESCE(excluded.tools, server_connections.tools),
                        last_interaction=COALESCE(excluded.last_interaction, server_connections.last_interaction),
                        error_message=excluded.error_message, updated_at=excluded.updated_at""",
                        (data["connection_id"], data.get("server_name"), data.get("module"),
                         data.get("status"), encode(data.get("tools")), data.get("last_interaction"),
                         data.get("error_message"), event["timestamp"]))


class SafeLogger:
    """Disable persistence after a storage failure while allowing execution to continue."""
    def __init__(self, logger=None):
        self.logger = logger

    def __getattr__(self, name):
        def call(*args, **kwargs):
            if self.logger is None:
                return None
            try:
                return getattr(self.logger, name)(*args, **kwargs)
            except Exception:
                monitoring_warning()
                try:
                    self.logger.close()
                except Exception:
                    pass
                self.logger = None
                return None
        return call


def safe_logger(logger=None):
    if isinstance(logger, SafeLogger):
        return logger
    if logger is not None:
        return SafeLogger(logger)
    try:
        return SafeLogger(ExecutionLogger())
    except Exception:
        monitoring_warning()
        return SafeLogger()


class HistoryStore:
    """Read-only monitoring queries for a separate UI process."""
    def __init__(self, path=DEFAULT_DB):
        self.path = Path(path)

    def query(self, sql, params=()):
        if not self.path.exists():
            return []
        uri = self.path.resolve().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            db.row_factory = sqlite3.Row
            try:
                return [dict(row) for row in db.execute(sql, params)]
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc):
                    return []
                raise
        finally:
            db.close()

    def tasks(self):
        return [redact(row) for row in self.query("SELECT * FROM tasks ORDER BY started_at DESC LIMIT 200")]

    def steps(self, task_id):
        return [self.decode_row(row, ("input_arguments", "output_result", "depends_on"))
                for row in self.query("SELECT * FROM steps WHERE task_id=? ORDER BY start_time, step_id", (task_id,))]

    def events(self, task_id=None, limit=None):
        if task_id and limit is None:
            rows = self.query("SELECT event_json FROM event_journal WHERE task_id=? ORDER BY rowid DESC", (task_id,))
        elif task_id:
            rows = self.query("SELECT event_json FROM event_journal WHERE task_id=? ORDER BY rowid DESC LIMIT ?",
                              (task_id, limit))
        else:
            rows = self.query("SELECT event_json FROM event_journal ORDER BY rowid DESC LIMIT ?", (limit or 500,))
        return [redact(json.loads(row["event_json"])) for row in reversed(rows)]

    def servers(self):
        return [self.decode_row(row, ("tools",)) for row in
                self.query("SELECT * FROM server_connections ORDER BY updated_at DESC")]

    def invocations(self, task_id):
        return [self.decode_row(row, ("input_arguments", "output_result")) for row in
                self.query("SELECT * FROM invocations WHERE task_id=? ORDER BY start_time", (task_id,))]

    def server_errors(self, module):
        rows = self.query("""SELECT event_json FROM event_journal
            WHERE event_type IN ('server.connection_failed', 'server.disconnected', 'server.disabled', 'server.tools_disabled')
            ORDER BY rowid DESC LIMIT 200""")
        events = [json.loads(row["event_json"]) for row in rows]
        return [redact(event) for event in events
                if event["data"].get("module") == module and event.get("error_message")][:5]

    @staticmethod
    def decode_row(row, fields):
        for field in fields:
            if row.get(field):
                try:
                    row[field] = json.loads(row[field])
                except (ValueError, TypeError):
                    pass
        return redact(row)
