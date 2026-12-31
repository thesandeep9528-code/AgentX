"""Phase 7 correction tests. Model responses are explicit test fixtures."""

import json
import unittest

from agent.evaluator import evaluate_task
from agent.error_classifier import classify_error
from agent.executor import run_instruction
from agent.planner import Planner
from agent.result_processor import validate_evidence
from agent.self_corrector import SelfCorrector
from agent.task_memory import TaskMemory
from config import Settings
from mcp_client.server_manager import connected_servers
from mcp_client.tool_registry import ToolInfo, ToolRegistry
from monitoring.event_manager import EventManager
from monitoring.execution_logger import ExecutionLogger
from test_executor import FakeSession, evaluation, plan, response, step


def draft(steps):
    return {"status": "ready", "objective": "Test", "steps": steps, "questions": []}


class ScriptedLLM:
    def __init__(self, plans=(), assessments=()):
        self.plans = iter(plans)
        self.assessments = iter(assessments)
        self.contexts = []

    def complete_json(self, system, user):
        if system.startswith("You are the AgentX planning"):
            self.contexts.append(json.loads(user))
            return next(self.plans)
        if system.startswith("Evaluate"):
            return next(self.assessments)
        raise AssertionError("Unexpected model request")


class Phase7Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.logger = ExecutionLogger(":memory:")
        self.addCleanup(self.logger.close)
        self.settings = Settings(max_execution_iterations=3)

    async def test_01_incomplete_evidence_overrides_confident_model(self):
        history = [{"steps": {"a": {"step_id": "a", "execution_status": "completed",
                                    "output_result": {"ok": True, "results": []}}}}]
        result, checks = await evaluate_task("Research sources", history, ToolRegistry(),
                                            ScriptedLLM(assessments=[evaluation()]))
        self.assertFalse(result.task_completed)
        self.assertIn("empty_results", [x["code"] for x in checks["issues"]])
        self.assertTrue(result.missing_information)

    async def test_02_safe_argument_repair_and_unknown_tool_rejection(self):
        registry = ToolRegistry()
        registry.register(ToolInfo("fixture", "count", "Count", {
            "type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}))
        corrector = SelfCorrector(registry)
        raw = draft([step("a", "count", "fixture", {"value": "12"})])
        fixed = corrector.repair_candidate(raw, 10, "task")
        self.assertEqual(fixed["steps"][0]["arguments"]["value"], 12)
        raw["steps"][0]["arguments"]["value"] = "twelve"
        self.assertIsNone(corrector.repair_candidate(raw, 10, "task"))
        raw["steps"][0]["tool_name"] = "unknown"
        self.assertIsNone(corrector.repair_candidate(raw, 10, "task"))

    async def test_03_real_mcp_cross_round_chaining(self):
        async with connected_servers() as connections:
            self.assertFalse(connections.errors)
            llm = ScriptedLLM([
                draft([step("a", "calculate", "AgentX Utilities", {"expression": "6 * 7"})]),
                draft([step("b", "format_data", "AgentX Utilities",
                            {"data": [{"$from_step": "i1_a", "path": "/result"}]}, ["i1_a"])])
            ], [evaluation(False), evaluation()])
            result = await run_instruction("Calculate and format the result", connections.registry,
                connections.sessions, self.logger, settings=self.settings, planner=Planner(connections.registry, llm))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["steps"][1]["steps"]["i2_b"]["output_result"]["formatted"], "[\n  42\n]")
        self.assertIn("i1_a", llm.contexts[1]["prior_results"]["available_prior_steps"])
        self.assertEqual(self.logger.db.execute("SELECT count(*) FROM invocations").fetchone()[0], 2)
        self.assertTrue(TaskMemory(self.logger, result["task_id"]).entries(kind="evaluation"))

    async def test_04_alternative_from_discovered_registry(self):
        registry = ToolRegistry()
        for name in ("web_search", "extract_webpage"):
            registry.register(ToolInfo("AgentX Research", name, "Read research source content", {
                "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}))
        async def handler(name, args):
            if name == "web_search":
                return response({"ok": False, "error": {"code": "fetch_error", "message": "Network failure"}})
            return response({"ok": True, "url": "https://example.org/source",
                             "text": "The source provides information for this research task."})
        # Session fixtures exercise correction decisions without external providers.
        session = FakeSession(handler)
        llm = ScriptedLLM([
            draft([step("a", "web_search", "AgentX Research", {"query": "source"})]),
            draft([step("b", "extract_webpage", "AgentX Research", {"query": "source"})])
        ], [evaluation(False), evaluation()])
        result = await run_instruction("Read research source", registry, {"AgentX Research": session},
            self.logger, settings=self.settings, planner=Planner(registry, llm))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual([x[0] for x in session.calls], ["web_search", "extract_webpage"])
        self.assertTrue(llm.contexts[1]["prior_results"]["correction"]["errors"][0]["alternative_tools"])

    async def test_05_conflicting_sources_are_reported(self):
        history = [{"steps": {"a": {"step_id": "a", "execution_status": "completed",
            "output_result": {"results": [
                {"name": "Example", "title": "First", "url": "https://example.org/a", "price": 10},
                {"name": "Example", "title": "Second", "url": "https://example.org/b", "price": 20}]}}}}]
        result, checks = await evaluate_task("Compare sources", history, ToolRegistry(),
                                            ScriptedLLM(assessments=[evaluation()]))
        self.assertEqual(result.quality_status, "conflicting")
        self.assertIn("source_conflict", [x["code"] for x in checks["issues"]])

    async def test_06_iteration_limit(self):
        registry = ToolRegistry()
        registry.register(ToolInfo("AgentX Utilities", "calculate", "Calculate", {
            "type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]}))
        async def handler(name, args):
            return response({"ok": True, "results": []})
        session = FakeSession(handler)
        llm = ScriptedLLM([draft([step("a", "calculate", "AgentX Utilities", {"expression": str(i)})])
                           for i in range(3)], [evaluation(False)] * 3)
        result = await run_instruction("Find results", registry, {"AgentX Utilities": session}, self.logger,
            settings=self.settings, planner=Planner(registry, llm))
        self.assertEqual(result["status"], "iteration_limit")
        self.assertEqual(len(session.calls), 3)

    async def test_06a_provider_auth_failure_stops_without_unrelated_replanning(self):
        registry = ToolRegistry()
        registry.register(ToolInfo("AgentX Travel", "search_flights", "Search real available flights", {
            "type": "object", "properties": {"origin": {"type": "string"},
                "destination": {"type": "string"}, "date": {"type": "string"}},
            "required": ["origin", "destination", "date"], "additionalProperties": False}))
        async def handler(name, args):
            return response({"ok": False, "error": {"code": "provider_auth",
                "message": "SerpApi rejected the configured credentials."}})
        session = FakeSession(handler)
        llm = ScriptedLLM([draft([step("flight", "search_flights", "AgentX Travel",
            {"origin": "DEL", "destination": "DXB", "date": "2027-01-02"})])], [evaluation(False)])
        result = await run_instruction("Find flights", registry, {"AgentX Travel": session}, self.logger,
            settings=self.settings, planner=Planner(registry, llm))
        self.assertEqual(result["status"], "failed")
        self.assertIn("SERPAPI_KEY", result["error"])
        self.assertIn("SerpApi rejected", result["error"])
        self.assertEqual(len(llm.contexts), 1)
        self.assertEqual(len(session.calls), 1)
        decision = classify_error({"output_result": {"ok": False, "error": {
            "code": "provider_auth", "message": "SerpApi rejected the configured credentials."}}},
            registry=registry, server="AgentX Travel", tool="search_flights")
        self.assertEqual(decision.code, "authentication_error")
        self.assertEqual(decision.alternative_tools, [])

    async def test_06b_repeated_invalid_plan_stops_before_iteration_limit(self):
        invalid_clarification = {"status": "clarification", "objective": "Test", "steps": [], "questions": []}
        llm = ScriptedLLM([invalid_clarification, invalid_clarification])
        result = await run_instruction("Test", ToolRegistry(), {}, self.logger,
            settings=self.settings, planner=Planner(ToolRegistry(), llm))
        self.assertEqual(result["status"], "failed")
        self.assertIn("same invalid plan", result["error"])
        self.assertEqual(len(llm.contexts), 2)

    async def test_07_clarification_recovers_completed_steps(self):
        async with connected_servers() as connections:
            registry = connections.registry
            first = ScriptedLLM([draft([step("a", "calculate", "AgentX Utilities", {"expression": "2 + 3"})])],
                                [evaluation(False, ["How should I format it?"])])
            paused = await run_instruction("Calculate and format", registry, connections.sessions, self.logger,
                settings=self.settings, planner=Planner(registry, first))
            self.assertEqual(paused["status"], "clarification")
            second = ScriptedLLM([draft([step("b", "format_data", "AgentX Utilities",
                {"data": [{"$from_step": "i1_a", "path": "/result"}]}, ["i1_a"])])], [evaluation()])
            resumed = await run_instruction("Format as JSON", registry, connections.sessions, self.logger,
                settings=self.settings, planner=Planner(registry, second),
                initial_context={"parent_task_id": paused["task_id"]})
        self.assertEqual(resumed["status"], "completed", resumed)
        self.assertEqual(self.logger.db.execute("SELECT count(*) FROM invocations").fetchone()[0], 2)
        self.assertIn("i1_a", second.contexts[0]["prior_results"]["available_prior_steps"])

    async def test_08_approval_cannot_be_bypassed(self):
        registry = ToolRegistry()
        registry.register(ToolInfo("External", "submit", "Submit application", {"type": "object"}))
        async def handler(name, args):
            self.fail("Unapproved action must never be invoked")
        session = FakeSession(handler)
        llm = ScriptedLLM([draft([step("a", "submit", "External", {})])], [evaluation(False)])
        result = await run_instruction("Submit", registry, {"External": session}, self.logger,
            settings=self.settings, planner=Planner(registry, llm))
        self.assertEqual(result["status"], "failed")
        self.assertFalse(session.calls)

    async def test_09_duplicate_success_is_not_reinvoked(self):
        registry = ToolRegistry()
        registry.register(ToolInfo("AgentX Utilities", "calculate", "Calculate", {
            "type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]}))
        async def handler(name, args):
            return response({"ok": True, "result": 5})
        session = FakeSession(handler)
        p = draft([step("a", "calculate", "AgentX Utilities", {"expression": "2+3"})])
        llm = ScriptedLLM([p, p], [evaluation(False), evaluation(False)])
        result = await run_instruction("Calculate", registry, {"AgentX Utilities": session}, self.logger,
            settings=self.settings, planner=Planner(registry, llm))
        self.assertEqual(len(session.calls), 1)
        self.assertNotEqual(result["status"], "completed")
