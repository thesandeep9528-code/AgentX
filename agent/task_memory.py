"""Task-scoped execution memory in the existing SQLite database."""

import json

from monitoring.event_manager import monitoring_warning, redact, utc_now
from monitoring.execution_logger import SafeLogger


class TaskMemory:
    def __init__(self, logger, task_id):
        self.task_id = task_id
        source = logger.logger if isinstance(logger, SafeLogger) else logger
        self.db = getattr(source, "db", None)
        if self.db:
            try:
                with self.db:
                    self.db.execute("""CREATE TABLE IF NOT EXISTS task_memory (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                        kind TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL)""")
                    self.db.execute("CREATE INDEX IF NOT EXISTS memory_task_idx ON task_memory(task_id, id)")
            except Exception:
                monitoring_warning()
                self.db = None

    def record(self, kind, payload):
        if self.db is None:
            return
        try:
            data = json.dumps(redact(payload, bounded=False), ensure_ascii=False, default=str, allow_nan=False)
            with self.db:
                self.db.execute("INSERT INTO task_memory(task_id,kind,payload,created_at) VALUES (?,?,?,?)",
                                (self.task_id, kind, data, utc_now()))
        except Exception:
            monitoring_warning()
            self.db = None

    def entries(self, task_id=None, kind=None):
        if self.db is None:
            return []
        try:
            sql = "SELECT kind,payload,created_at FROM task_memory WHERE task_id=?"
            params = [task_id or self.task_id]
            if kind:
                sql += " AND kind=?"
                params.append(kind)
            rows = self.db.execute(sql + " ORDER BY id", params)
            return [{"kind": r[0], "payload": json.loads(r[1]), "created_at": r[2]} for r in rows]
        except Exception:
            monitoring_warning()
            return []

    def clarification_steps(self, parent_id):
        """Recover only completed, recorded steps from a paused parent task."""
        if not self.db or not isinstance(parent_id, str):
            raise ValueError("Cannot recover the previous task safely.")
        try:
            task = self.db.execute("SELECT status FROM tasks WHERE task_id=?", (parent_id,)).fetchone()
            if not task or task[0] != "clarification":
                raise ValueError("The parent task is unavailable or is not awaiting clarification.")
            inherited = self.entries(parent_id, "inherited_steps")
            steps = dict(inherited[-1]["payload"]) if inherited else {}
            rows = self.db.execute("""SELECT task_id,step_id,tool_name,server_name,input_arguments,
                output_result,execution_status,depends_on FROM steps
                WHERE task_id=? AND execution_status='completed'""", (parent_id,))
            for row in rows:
                item = dict(row)
                for key in ("input_arguments", "output_result", "depends_on"):
                    item[key] = json.loads(item[key]) if item.get(key) else None
                steps[item["step_id"]] = item
            return steps
        except ValueError:
            raise
        except Exception:
            monitoring_warning()
            raise ValueError("Cannot recover the previous task safely.") from None
