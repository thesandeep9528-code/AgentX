"""Execution tests using explicit MCP response fixtures and real stdio sessions."""

import asyncio
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent.executor import (ExecutionEngine, ExecutionError, resolve_arguments,
                            run_instruction, transient_failure)
from config import Settings
from mcp_client.server_manager import connected_servers
from mcp_client.tool_registry import ToolInfo, ToolRegistry
from monitoring.event_manager import EventManager
from monitoring.execution_logger import ExecutionLogger


def response(payload):
    return SimpleNamespace(structuredContent=payload, content=[], isError=False)


def step(name, tool, server, args, deps=(), execution="sequential"):
    return {"step_id": name, "description": tool, "tool_name": tool, "server_name": server,
            "arguments": args, "depends_on": list(deps), "execution_type": execution}


def plan(steps):
    return {"task_id": str(uuid.uuid4()), "status": "ready", "objective": "Test objective",
            "steps": steps, "questions": []}


def evaluation(complete=True, questions=None):
    return {"task_completed": complete, "quality_status": "complete" if complete else "incomplete",
            "missing_information": [], "detected_issues": [], "recommended_next_action": "Continue" if not complete else "",
            "confidence": 0.9, "questions": questions or [], "summary": "Done" if complete else ""}


def fixture_registry():
    registry = ToolRegistry()
    for name, props in (
        ("first", {"value": {"type": "integer"}}),
        ("second", {"value": {"type": "integer"}}),
    ):
        registry.register(ToolInfo("test", name, name, {"type": "object", "properties": props,
            "required": ["value"], "additionalProperties": False}))
    return registry


class FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return await self.handler(name, arguments)


class ExecutorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from agent.approval import requires_approval
        policy = patch("agent.executor.requires_approval",
                       side_effect=lambda server, tool: False if server == "test" else requires_approval(server, tool))
        policy.start()
        self.addCleanup(policy.stop)
        from agent.approval import is_retry_safe
        retry = patch("agent.executor.is_retry_safe", side_effect=lambda server, tool:
                      True if server == "test" else is_retry_safe(server, tool))
        retry.start()
        self.addCleanup(retry.stop)
        self.logger = ExecutionLogger(":memory:")
        self.addCleanup(self.logger.close)
        self.registry = fixture_registry()
        self.events = EventManager()

    def engine(self, session, **settings):
        return ExecutionEngine(self.registry, {"test": session}, self.logger, self.events,
                               Settings(**settings))

    async def test_sequential_chaining_and_persistence(self):
        async def handler(name, args):
            return response({"ok": True, "value": args["value"] + 1})
        session = FakeSession(handler)
        p = plan([step("a", "first", "test", {"value": 4}),
                  step("b", "second", "test", {"value": {"$from_step": "a", "path": "/value"}}, ["a"])])
        async with self.events.subscribe() as queue:
            result = await self.engine(session).execute_plan(p)
            events = []
            while not queue.empty():
                events.append(queue.get_nowait()["type"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(session.calls[1][1]["value"], 5)
        self.assertEqual(events[0], "task.started")
        self.assertEqual(events[-1], "task.completed")
        self.assertEqual(self.logger.db.execute("SELECT count(*) FROM invocations").fetchone()[0], 2)
        row = self.logger.db.execute("SELECT input_arguments FROM invocations WHERE step_id='b'").fetchone()
        self.assertEqual(json.loads(row[0]), {"value": 5})

    async def test_sqlite_persists_after_reopen(self):
        async def handler(name, args):
            return response({"ok": True, "value": args["value"]})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "execution.sqlite3"
            logger = ExecutionLogger(path)
            p = plan([step("a", "first", "test", {"value": 7})])
            try:
                await ExecutionEngine(self.registry, {"test": FakeSession(handler)}, logger).execute_plan(p)
            finally:
                logger.close()
            reopened = ExecutionLogger(path)
            try:
                row = reopened.db.execute("SELECT output_result FROM invocations").fetchone()
                self.assertEqual(json.loads(row[0])["value"], 7)
            finally:
                reopened.close()

    async def test_parallel_and_mixed(self):
        started = set()
        gate = asyncio.Event()
        async def handler(name, args):
            if args["value"] in (1, 2):
                started.add(args["value"])
                if len(started) == 2:
                    gate.set()
                await asyncio.wait_for(gate.wait(), 2)
            return response({"ok": True, "value": args["value"]})
        session = FakeSession(handler)
        p = plan([step("a", "first", "test", {"value": 1}, execution="parallel"),
                  step("b", "second", "test", {"value": 2}, execution="parallel"),
                  step("c", "first", "test", {"value": 3}, ["a", "b"])])
        result = await self.engine(session).execute_plan(p)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(gate.is_set())
        self.assertEqual(session.calls[-1][1]["value"], 3)

    async def test_retry_and_failed_dependency(self):
        count = 0
        async def handler(name, args):
            nonlocal count
            count += 1
            if count == 1:
                return response({"ok": False, "error": {"code": "http_error", "message": "HTTP 503"}})
            return response({"ok": True, "value": 9})
        session = FakeSession(handler)
        result = await self.engine(session, max_tool_retries=1).execute_plan(
            plan([step("a", "first", "test", {"value": 1})]))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(count, 2)
        statuses = [r[0] for r in self.logger.db.execute("SELECT execution_status FROM invocations ORDER BY attempt")]
        self.assertEqual(statuses, ["failed", "completed"])
        async def fail(name, args):
            return response({"ok": False, "error": {"code": "invalid", "message": "Bad input"}})
        failed = FakeSession(fail)
        result = await self.engine(failed).execute_plan(plan([
            step("a", "first", "test", {"value": 1}), step("b", "second", "test", {"value": 2}, ["a"])]))
        self.assertEqual(result["steps"]["a"]["execution_status"], "failed")
        self.assertEqual(result["steps"]["b"]["execution_status"], "skipped")
        self.assertEqual(len(failed.calls), 1)

    async def test_completed_prior_tool_output_is_reused_without_second_call(self):
        async def handler(name, args):
            return response({"ok": True, "value": args["value"] + 1})
        session = FakeSession(handler)
        engine = self.engine(session)
        prior = {"old": {"task_id": "prior-task", "step_id": "old", "tool_name": "first",
            "server_name": "test", "input_arguments": {"value": 4},
            "output_result": {"ok": True, "value": 5}, "execution_status": "completed",
            "depends_on": []}}
        engine.seed_prior(prior)
        result = await engine.execute_steps(plan([step("new", "first", "test", {"value": 4})]), prior)
        self.assertEqual(session.calls, [])
        self.assertEqual(result["new"]["execution_status"], "completed")
        self.assertEqual(result["new"]["output_result"], {"ok": True, "value": 5})

    async def test_completed_output_is_reused_across_planning_iterations(self):
        async def handler(name, args):
            return response({"ok": True, "value": args["value"] + 1})
        session = FakeSession(handler)
        engine = self.engine(session)
        first = await engine.execute_steps(plan([step("first", "first", "test", {"value": 4})]))
        second = await engine.execute_steps(plan([step("again", "first", "test", {"value": 4})]), first)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(second["again"]["execution_status"], "completed")
        self.assertEqual(second["again"]["output_result"], {"ok": True, "value": 5})

    async def test_timeout_disconnect_and_invalid_arguments(self):
        async def slow(name, args):
            await asyncio.sleep(1)
        session = FakeSession(slow)
        result = await self.engine(session, tool_timeout_seconds=0.01).execute_plan(
            plan([step("a", "first", "test", {"value": 1})]))
        self.assertIn("timed out", result["steps"]["a"]["error_message"])
        self.assertEqual(len(session.calls), 1)
        async def disconnected(name, args):
            raise ConnectionError
        session = FakeSession(disconnected)
        result = await self.engine(session).execute_plan(plan([step("a", "first", "test", {"value": 1})]))
        self.assertIn("connection", result["steps"]["a"]["error_message"])
        bad = plan([step("a", "first", "test", {"value": "wrong"})])
        with self.assertRaises(ValueError):
            await self.engine(session).execute_plan(bad)
        self.assertEqual(len(session.calls), 1)
        missing = ExecutionEngine(self.registry, {}, self.logger)
        result = await missing.execute_plan(plan([step("a", "first", "test", {"value": 1})]))
        self.assertIn("unavailable", result["steps"]["a"]["error_message"])

    async def test_resolved_arguments_are_validated(self):
        async def handler(name, args):
            return response({"ok": True, "value": "not an integer"})
        session = FakeSession(handler)
        p = plan([step("a", "first", "test", {"value": 1}),
                  step("b", "second", "test", {"value": {"$from_step": "a", "path": "/value"}}, ["a"])])
        result = await self.engine(session).execute_plan(p)
        self.assertEqual(result["steps"]["b"]["execution_status"], "failed")
        self.assertEqual(len(session.calls), 1)

    async def test_continuation_and_limit(self):
        async def handler(name, args):
            return response({"ok": True, "value": args["value"]})
        planner = MagicMock()
        p = plan([step("a", "first", "test", {"value": 1})])
        planner.plan.side_effect = [p, plan([step("b", "second", "test", {"value": 2})])]
        planner.llm.complete_json.side_effect = [
            evaluation(False), evaluation()]
        result = await run_instruction("Test", self.registry, {"test": FakeSession(handler)}, self.logger,
                                       settings=Settings(max_execution_iterations=2), planner=planner)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["steps"]), 2)
        self.assertEqual(self.logger.db.execute("SELECT count(*) FROM invocations").fetchone()[0], 2)

    async def test_iteration_limit_and_clarification(self):
        async def handler(name, args):
            return response({"ok": True, "value": args["value"]})
        planner = MagicMock()
        planner.plan.return_value = plan([step("a", "first", "test", {"value": 1})])
        planner.llm.complete_json.return_value = evaluation(False)
        result = await run_instruction("Test", self.registry, {"test": FakeSession(handler)}, self.logger,
                                       settings=Settings(max_execution_iterations=1), planner=planner)
        self.assertEqual(result["status"], "incomplete")
        self.assertTrue(result["iteration_limit_reached"])
        self.assertIn("partial results", result["summary"])
        self.assertNotIn("error", result)
        planner.plan.return_value = {"task_id": "unused", "status": "clarification", "objective": "Test",
                                    "steps": [], "questions": ["Which date?"]}
        result = await run_instruction("Test", self.registry, {}, self.logger, planner=planner)
        self.assertEqual(result["status"], "clarification")
        self.assertEqual(result["questions"], ["Which date?"])


class RealMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_chained_pdf(self):
        logger = ExecutionLogger(":memory:")
        self.addCleanup(logger.close)
        filename = "phase4_test_" + uuid.uuid4().hex + ".pdf"
        path = Path(__file__).resolve().parents[1] / "generated_reports" / filename
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        async with connected_servers() as connections:
            self.assertFalse(connections.errors)
            from config import load_settings
            settings = load_settings()
            expected_tools = (14 + bool(settings.serpapi_key) +
                              bool(settings.amadeus_client_id and settings.amadeus_client_secret))
            self.assertEqual(len(connections.registry.list_tools()), expected_tools)
            p = plan([step("a", "calculate", "AgentX Utilities", {"expression": "1200 + 2500 + 800"}),
                      step("b", "create_pdf", "AgentX Documents", {
                          "content": {"$from_step": "a", "path": "/result", "format": "json"},
                          "filename": filename}, ["a"])])
            result = await ExecutionEngine(connections.registry, connections.sessions, logger).execute_plan(p)
            parallel = plan([
                step("a", "calculate", "AgentX Utilities", {"expression": "1 + 2"}, execution="parallel"),
                step("b", "calculate", "AgentX Utilities", {"expression": "3 + 4"}, execution="parallel")])
            parallel_result = await ExecutionEngine(connections.registry, connections.sessions, logger).execute_plan(parallel)
            self.assertEqual(parallel_result["status"], "completed")
        self.assertEqual(result["status"], "completed")
        self.assertTrue(path.read_bytes().startswith(b"%PDF"))
        self.assertEqual(result["steps"]["a"]["output_result"]["result"], 4500)
        self.assertEqual(logger.db.execute("SELECT count(*) FROM invocations").fetchone()[0], 4)

    async def test_research_report_and_optional_travel_discovery(self):
        logger = ExecutionLogger(":memory:")
        self.addCleanup(logger.close)
        root = Path(__file__).resolve().parents[1] / "generated_reports"
        names = ["phase4_test_" + uuid.uuid4().hex + ".pdf"]
        for name in names:
            self.addCleanup(lambda name=name: (root / name).unlink(missing_ok=True))
        async def research(name, args):
            return response({"ok": True, "results": [{"title": "Fixture source", "url": "https://example.org"}]})
        async with connected_servers() as connections:
            self.assertFalse(connections.errors)
            from config import load_settings
            settings = load_settings()
            travel_tools = {tool["tool_name"] for tool in connections.registry.list_tools()
                            if tool["server_name"] == "AgentX Travel"}
            if not settings.serpapi_key:
                self.assertNotIn("search_flights", travel_tools)
            if not (settings.amadeus_client_id and settings.amadeus_client_secret):
                self.assertIn("travel_server", connections.unavailable)
                self.assertNotIn("get_airline_details", travel_tools)
            sessions = dict(connections.sessions)
            sessions["AgentX Research"] = FakeSession(research)
            engine = ExecutionEngine(connections.registry, sessions, logger)
            research_plan = plan([
                step("a", "web_search", "AgentX Research", {"query": "fixture"}),
                step("b", "create_pdf", "AgentX Documents", {
                    "content": {"$from_step": "a", "path": "/results", "format": "json"},
                    "filename": names[0]}, ["a"])])
            self.assertEqual((await engine.execute_plan(research_plan))["status"], "completed")
        self.assertTrue((root / names[0]).read_bytes().startswith(b"%PDF"))

    async def test_unavailable_server(self):
        async with connected_servers(modules=["missing_server", "utility_server"]) as connections:
            self.assertIn("missing_server", connections.errors)
            self.assertIn("AgentX Utilities", connections.sessions)
