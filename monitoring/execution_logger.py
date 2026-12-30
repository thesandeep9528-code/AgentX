"""Persist execution state and actual MCP invocation records in SQLite."""

import json
import sqlite3
from pathlib import Path

from .event_manager import utc_now

DEFAULT_DB = Path(__file__).resolve().parents[1] / "database" / "agentx_execution.sqlite3"


def encode(value):
    return json.dumps(value, ensure_ascii=False, default=str) if value is not None else None


class ExecutionLogger:
    def __init__(self, path=DEFAULT_DB):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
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
        """)

    def close(self):
        self.db.close()

    def task_start(self, task_id, objective):
        try:
            with self.db:
                self.db.execute("INSERT INTO tasks VALUES (?, ?, ?, ?, NULL, NULL)",
                                (task_id, objective, "running", utc_now()))
        except sqlite3.IntegrityError:
            raise ValueError("Task ID already exists in the execution database.") from None

    def task_finish(self, task_id, status, error=None):
        with self.db:
            self.db.execute("UPDATE tasks SET status=?, completed_at=?, error_message=? WHERE task_id=?",
                            (status, utc_now(), error, task_id))

    def step(self, state):
        with self.db:
            self.db.execute("""INSERT OR REPLACE INTO steps VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (state["task_id"], state["step_id"], state["tool_name"], state["server_name"],
                 encode(state["input_arguments"]), encode(state["output_result"]),
                 state["execution_status"], state["start_time"], state["completion_time"],
                 state["execution_duration"], state["error_message"]))

    def invocation_start(self, invocation_id, state, attempt):
        with self.db:
            self.db.execute("""INSERT INTO invocations VALUES
                (?, ?, ?, ?, ?, ?, ?, NULL, 'running', ?, NULL, NULL, NULL)""",
                (invocation_id, state["task_id"], state["step_id"], state["tool_name"],
                 state["server_name"], attempt, encode(state["input_arguments"]), utc_now()))

    def invocation_finish(self, invocation_id, status, output, duration, error):
        with self.db:
            self.db.execute("""UPDATE invocations SET output_result=?, execution_status=?,
                completion_time=?, execution_duration=?, error_message=? WHERE invocation_id=?""",
                (encode(output), status, utc_now(), duration, error, invocation_id))
