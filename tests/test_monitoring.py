"""Phase 5 tests for real executor events, storage and monitoring resilience."""

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

from mcp import StdioServerParameters

from agent.executor import ExecutionEngine
from config import Settings
from mcp_client.client import connect_session
from mcp_client.server_manager import connected_servers
from mcp_client.tool_registry import ToolInfo, ToolRegistry
from monitoring.event_manager import EventManager, redact
from monitoring.execution_logger import ExecutionLogger, HistoryStore
from monitoring.task_monitor import TaskMonitor


def step(identifier, tool, server, arguments, dependencies=(), execution="sequential"):
    return {"step_id": identifier, "description": tool, "tool_name": tool, "server_name": server,
            "arguments": arguments, "depends_on": list(dependencies), "execution_type": execution}


def plan(steps):
    import uuid
    return {"task_id": str(uuid.uuid4()), "objective": "Monitoring test", "status": "ready",
            "steps": steps, "questions": []}


class MonitoringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from agent.approval import requires_approval
        policy = patch("agent.executor.requires_approval", side_effect=lambda server, tool:
                       False if server in ("fixture", "test", "Crash fixture") else requires_approval(server, tool))
        policy.start()
        self.addCleanup(policy.stop)
        from agent.approval import is_retry_safe
        retry = patch("agent.executor.is_retry_safe", side_effect=lambda server, tool:
                      True if server == "fixture" else is_retry_safe(server, tool))
        retry.start()
        self.addCleanup(retry.stop)

    async def test_real_parallel_sequential_events_and_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            logger = ExecutionLogger(path)
            events = EventManager()
            from monitoring.execution_logger import safe_logger
            protected = safe_logger(logger)
            events.attach_logger(protected)
            try:
                async with events.subscribe() as first, events.subscribe() as second:
                    async with connected_servers(events=events) as connections:
                        self.assertFalse(connections.errors)
                        p = plan([
                            step("a", "calculate", "AgentX Utilities", {"expression": "1+2"}, execution="parallel"),
                            step("b", "calculate", "AgentX Utilities", {"expression": "3+4"}, execution="parallel"),
                            step("c", "format_data", "AgentX Utilities", {"data": [
                                {"$from_step": "a", "path": "/result"},
                                {"$from_step": "b", "path": "/result"}]}, ["a", "b"])])
                        result = await ExecutionEngine(connections.registry, connections.sessions,
                                                       protected, events).execute_plan(p)
                        self.assertEqual(result["status"], "completed")
                    one, two = [], []
                    while not first.empty():
                        one.append(first.get_nowait())
                    while not second.empty():
                        two.append(second.get_nowait())
                self.assertEqual([e["event_id"] for e in one], [e["event_id"] for e in two])
                self.assertEqual(sum(e["event_type"] == "tool.started" for e in one), 3)
                self.assertEqual(sum(e["event_type"] == "tool.completed" for e in one), 3)
                store = HistoryStore(path)
                self.assertEqual(len(store.invocations(p["task_id"])), 3)
                self.assertEqual(store.tasks()[0]["status"], "completed")
                self.assertIsNotNone(store.tasks()[0]["duration"])
                self.assertEqual(len(store.steps(p["task_id"])), 3)
                monitor = TaskMonitor()
                for event in store.events(p["task_id"]):
                    monitor.apply(event)
                    monitor.apply(event)
                view = monitor.task(p["task_id"])
                self.assertEqual(view["completed_steps"], 3)
                self.assertEqual(len(view["timeline"]), 6)
                self.assertEqual(view["steps"]["c"]["depends_on"], ["a", "b"])
                servers = store.servers()
                travel = next(s for s in servers if s["module"] == "travel_server")
                self.assertEqual(travel["status"], "disconnected")
                from config import load_settings
                settings = load_settings()
                disabled_messages = [event["error_message"]
                                     for event in store.server_errors("travel_server")]
                if not settings.serpapi_key:
                    self.assertTrue(any("SERPAPI_KEY" in message for message in disabled_messages))
                if not (settings.amadeus_client_id and settings.amadeus_client_secret):
                    self.assertTrue(any("Amadeus credentials" in message for message in disabled_messages))
                self.assertTrue(all(s["status"] == "disconnected" for s in servers
                                    if s["module"] != "travel_server"))
            finally:
                logger.close()

    async def test_real_disconnect(self):
        logger = ExecutionLogger(":memory:")
        self.addCleanup(logger.close)
        events = EventManager()
        params = StdioServerParameters(command=sys.executable,
            args=[str(Path(__file__).parent / "fixtures" / "crash_server.py")])
        async with AsyncExitStack() as stack:
            name, tools, session = await connect_session(stack, params)
            registry = ToolRegistry()
            for tool in tools:
                registry.register(tool)
            result = await ExecutionEngine(registry, {name: session}, logger, events).execute_plan(
                plan([step("a", "terminate", name, {})]))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["steps"]["a"]["execution_status"], "failed")
        self.assertEqual(logger.db.execute("SELECT execution_status FROM invocations").fetchone()[0], "failed")

    async def test_retry_events_match_invocations(self):
        from test_executor import FakeSession, response
        logger = ExecutionLogger(":memory:")
        self.addCleanup(logger.close)
        events = EventManager()
        registry = ToolRegistry()
        registry.register(ToolInfo("fixture", "work", "fixture", {"type": "object", "properties": {}}))
        count = 0
        async def handler(name, args):
            nonlocal count
            count += 1
            return response({"ok": False, "error": {"code": "http_error", "message": "HTTP 503"}} if count == 1
                            else {"ok": True})
        async with events.subscribe() as queue:
            result = await ExecutionEngine(registry, {"fixture": FakeSession(handler)}, logger, events,
                Settings(max_tool_retries=1)).execute_plan(plan([step("a", "work", "fixture", {})]))
            records = []
            while not queue.empty():
                records.append(queue.get_nowait())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sum(e["event_type"] == "tool.started" for e in records), count)
        self.assertEqual(sum(e["event_type"] == "tool.failed" for e in records), 1)
        self.assertEqual(sum(e["event_type"] == "retry.started" for e in records), 1)

    async def test_storage_failure_does_not_stop_execution(self):
        from test_executor import FakeSession, response, fixture_registry
        class BrokenLogger:
            def task_start(self, *args):
                raise sqlite3.OperationalError("unavailable")
            def close(self):
                pass
        async def handler(name, args):
            return response({"ok": True})
        with self.assertWarns(RuntimeWarning):
            result = await ExecutionEngine(fixture_registry(), {"test": FakeSession(handler)},
                BrokenLogger()).execute_plan(plan([step("a", "first", "test", {"value": 1})]))
        self.assertEqual(result["status"], "completed")

    def test_redaction_and_limits(self):
        with patch("monitoring.event_manager.load_settings", return_value=Settings(openai_api_key="test-key")):
            data = redact({"password": "hidden", "nested": {"api_key": "hidden"},
                           "text": "Bearer abc123 test-key", "formatted": '{"token":"hidden"}',
                           "long": "x" * 5000})
        serialized = json.dumps(data)
        for secret in ("hidden", "abc123", "test-key"):
            self.assertNotIn(secret, serialized)
        self.assertLess(len(data["long"]), 1100)

    def test_delayed_events_and_cleanup(self):
        events = EventManager()
        start = events.emit("step.status", "t", step_id="s", status="running")
        end = events.emit("step.status", "t", step_id="s", status="completed")
        monitor = TaskMonitor()
        monitor.apply(end)
        monitor.apply(start)
        monitor.apply(end)
        self.assertEqual(monitor.tasks["t"]["steps"]["s"]["status"], "completed")

    def test_migration_preserves_legacy_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite3"
            db = sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE tasks (task_id TEXT PRIMARY KEY, objective TEXT, status TEXT,
                    started_at TEXT, completed_at TEXT, error_message TEXT);
                CREATE TABLE steps (task_id TEXT, step_id TEXT, tool_name TEXT, server_name TEXT,
                    input_arguments TEXT, output_result TEXT, execution_status TEXT, start_time TEXT,
                    completion_time TEXT, execution_duration REAL, error_message TEXT,
                    PRIMARY KEY(task_id, step_id));
                INSERT INTO tasks VALUES ('old', 'Legacy', 'completed', '2025-01-01T00:00:00+00:00', NULL, NULL);
                INSERT INTO steps VALUES ('old', 's', 'tool', 'server', '{}', '{"ok":true}',
                    'completed', NULL, NULL, 1, NULL);
            """)
            db.close()
            logger = ExecutionLogger(path)
            try:
                logger.task_start("new", "password=hidden")
                logger.task_finish("new", "completed", summary="Done")
            finally:
                logger.close()
            store = HistoryStore(path)
            self.assertEqual(len(store.tasks()), 2)
            self.assertEqual(store.steps("old")[0]["output_result"], {"ok": True})
            self.assertNotIn("hidden", json.dumps(store.tasks()))
