"""Reduce real executor events into a task timeline."""

from datetime import datetime, timezone

from .execution_logger import elapsed


class TaskMonitor:
    def __init__(self):
        self.tasks = {}
        self._seen = set()
        self._versions = {}

    def apply(self, event):
        event_id = event.get("event_id")
        if not event_id or event_id in self._seen:
            return
        self._seen.add(event_id)
        task_id = event.get("task_id")
        if not task_id:
            return
        task = self.tasks.setdefault(task_id, {"task_id": task_id, "status": "unknown",
            "objective": "", "started_at": None, "completed_at": None, "steps": {}, "timeline": []})
        kind = event.get("event_type", event.get("type"))
        data = event.get("data", {})
        version = (event.get("timestamp", ""), event.get("sequence", 0))
        if kind in ("task.started", "task.completed"):
            if kind == "task.started":
                task["started_at"] = event["timestamp"]
                task["objective"] = data.get("objective", "")
            key = (task_id, "task")
            if version >= self._versions.get(key, ("", -1)):
                self._versions[key] = version
                task["status"] = event.get("status") or data.get("status", "unknown")
                if kind == "task.completed":
                    task["completed_at"] = event["timestamp"]
        step_id = event.get("step_id")
        if kind == "step.status" and step_id:
            key = (task_id, step_id)
            if version >= self._versions.get(key, ("", -1)):
                self._versions[key] = version
                task["steps"][step_id] = {"step_id": step_id, "status": event.get("status"),
                    "tool_name": event.get("tool_name"), "server_name": event.get("server_name"),
                    "depends_on": data.get("depends_on", []), "input": event.get("input_summary"),
                    "output": event.get("output_summary"), "duration": event.get("duration"),
                    "error": event.get("error_message")}
        if kind in ("tool.started", "tool.completed", "tool.failed", "retry.started") or kind.startswith("research."):
            task["timeline"].append(event)
            task["timeline"].sort(key=lambda item: (item["timestamp"], item.get("sequence", 0)))

    def task(self, task_id, now=None):
        task = self.tasks.get(task_id)
        if task is None:
            return None
        end = task["completed_at"] or now or datetime.now(timezone.utc).isoformat()
        return {**task, "duration": elapsed(task["started_at"], end),
                "running_tools": [s for s in task["steps"].values() if s["status"] in ("running", "retrying")],
                "completed_steps": sum(s["status"] == "completed" for s in task["steps"].values()),
                "total_steps": len(task["steps"])}

    async def listen(self, events):
        async with events.subscribe() as queue:
            while True:
                self.apply(await queue.get())
