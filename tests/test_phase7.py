"""Phase 7 correction tests. Model responses are explicit test fixtures."""

import json
import unittest

from agent.evaluator import Evaluation, evaluate_task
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

    async def test_01a_failed_source_extraction_is_non_blocking_when_other_source_succeeded(self):
        history = [{"steps": {
            "search": {"step_id": "search", "server_name": "AgentX Research", "tool_name": "web_search",
                       "execution_status": "completed", "output_result": {"ok": True, "results": []}},
            "blocked": {"step_id": "blocked", "server_name": "AgentX Research", "tool_name": "extract_webpage",
                        "execution_status": "failed", "output_result": {"ok": False},
                        "error_message": "Webpage returned HTTP 403."},
            "extracted": {"step_id": "extracted", "server_name": "AgentX Research", "tool_name": "extract_webpage",
                          "execution_status": "completed", "output_result": {"ok": True, "text": "Actual source text."}},
        }}]
        checks = validate_evidence("Research", history)
        blocked = next(issue for issue in checks["issues"] if issue["code"] == "source_unavailable")
        self.assertFalse(blocked["blocking"])

    async def test_01b_source_http_errors_are_not_provider_credential_errors(self):
        for status, expected in ((403, "source_access_denied"), (429, "source_rate_limited")):
            decision = classify_error({"output_result": {"ok": False, "error": {
                "code": "http_error", "message": f"Webpage returned HTTP {status}."}}},
                server="AgentX Research", tool="extract_webpage")
            self.assertEqual(decision.code, expected)
        reference = classify_error("Referenced output path does not exist.",
                                   server="AgentX Travel", tool="compare_flights")
        self.assertEqual(reference.code, "invalid_reference")
        self.assertTrue(reference.argument_correction)

    async def test_01c_inconsistent_evaluator_json_recovers_as_incomplete(self):
        history = [{"steps": {"a": {"step_id": "a", "execution_status": "completed",
                                    "output_result": {"ok": True, "result": 5}}}}]
        invalid = evaluation(True)
        invalid["quality_status"] = "incomplete"
        result, _ = await evaluate_task("Calculate", history, ToolRegistry(),
                                        ScriptedLLM(assessments=[invalid]))
        self.assertFalse(result.task_completed)
        self.assertIn(result.quality_status, ("incomplete", "invalid"))

    async def test_01d_verified_single_utility_result_skips_evaluator_model_call(self):
        registry = ToolRegistry()
        registry.register(ToolInfo("AgentX Utilities", "calculate", "Calculate", {
            "type": "object", "properties": {"expression": {"type": "string"}},
            "required": ["expression"]}, {"type": "object", "properties": {
                "ok": {"type": "boolean"}, "result": {"type": "number"}},
                "required": ["ok", "result"]}))
        history = [{"steps": {"sum": {
            "step_id": "sum", "server_name": "AgentX Utilities", "tool_name": "calculate",
            "input_arguments": {"expression": "1200 + 2500 + 800"},
            "execution_status": "completed", "output_result": {"ok": True, "result": 4500}}}}]
        result, checks = await evaluate_task("Calculate the total", history, registry, ScriptedLLM())
        self.assertTrue(result.task_completed)
        self.assertIn("4500", result.summary)
        self.assertFalse(any(issue["blocking"] for issue in checks["issues"]))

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

    async def test_02d_unique_discovered_tool_server_name_is_repaired(self):
        registry = ToolRegistry()
        registry.register(ToolInfo("AgentX Utilities", "calculate", "Calculate", {
            "type": "object", "properties": {"expression": {"type": "string"}},
            "required": ["expression"]}))
        registry.register(ToolInfo("AgentX Research", "web_search", "Search", {
            "type": "object", "properties": {"query": {"type": "string"}},
            "required": ["query"]}))
        candidate = draft([
            step("total", "calculate", "AgentX Travel", {"expression": "flight_cost + hotel_cost"}),
            step("search", "web_search", "AgentX Research", {"query": "budget hotel prices in Dubai"}),
        ])
        repaired = SelfCorrector(registry).repair_candidate(candidate, 10, "task")
        self.assertEqual([item["tool_name"] for item in repaired["steps"]], ["web_search"])

    async def test_02a_answered_trip_clarifications_are_not_asked_again(self):
        assessment = Evaluation.model_validate(evaluation(False, [
            "What is your return date from Dubai?",
            "Do you have any specific activities in mind for the itinerary?",
            "What specific hotel choice do you prefer from the budget hotel options?",
            "What is the exchange rate from INR to USD to assess the budget?",
            "What is the preferred flight option to summarize for total cost?",
            "Can you confirm the total budget in INR 50,000 for the trip, including expenses?",
            "How much of the total budget should I allocate to hotels?",
            "What preferred type of accommodation or specific areas in Dubai do you want to focus on?",
        ]))
        registry = ToolRegistry()
        registry.register(ToolInfo("AgentX Travel", "search_flights", "Search real flights", {
            "type": "object", "properties": {"origin": {"type": "string"},
                "destination": {"type": "string"}, "date": {"type": "string"}},
            "required": ["origin", "destination", "date"]}))
        decision = SelfCorrector(registry).decide(
            assessment, [], "Plan my 3-day Dubai trip with budget hotels", {
                "clarification_answer": "5 Jan 2027; INR 50,000 total budget; no activity preference"})
        self.assertNotEqual(decision.action, "clarification")
        self.assertEqual(decision.questions, [])

    async def test_02b_symbolic_trip_total_is_removed_for_evidence_based_summary(self):
        registry = ToolRegistry()
        registry.register(ToolInfo("AgentX Research", "web_search", "Search real web sources", {
            "type": "object", "properties": {"query": {"type": "string"}},
            "required": ["query"], "additionalProperties": False}))
        registry.register(ToolInfo("AgentX Utilities", "calculate", "Calculate numeric arithmetic", {
            "type": "object", "properties": {"expression": {"type": "string"}},
            "required": ["expression"], "additionalProperties": False}))
        candidate = draft([
            step("search", "web_search", "AgentX Research", {"query": "budget Dubai hotels"}),
            step("total", "calculate", "AgentX Utilities", {"expression": "FlightCost + HotelCost"}, ["search"]),
        ])
        repaired = SelfCorrector(registry).repair_candidate(candidate, 10, "task")
        self.assertIsNotNone(repaired)
        self.assertEqual([s["tool_name"] for s in repaired["steps"]], ["web_search"])

    async def test_02c_evidence_gaps_survive_empty_clarification_correction(self):
        registry = ToolRegistry()
        registry.register(ToolInfo("AgentX Research", "web_search", "Search real web sources", {
            "type": "object", "properties": {"query": {"type": "string"}},
            "required": ["query"], "additionalProperties": False}))
        registry.register(ToolInfo("AgentX Research", "extract_webpage", "Extract a web page", {
            "type": "object", "properties": {"url": {"type": "string"}},
            "required": ["url"], "additionalProperties": False}))
        async def handler(name, args):
            if name == "web_search":
                return response({"ok": True, "results": [{"title": "Evidence", "url": "https://example.org/evidence",
                    "description": "A source about the requested subject."}]})
            return response({"ok": True, "url": args["url"], "canonical_url": args["url"],
                             "text": "The source says the requested subject is documented."})
        invalid_clarification = {"status": "clarification", "objective": "Research", "steps": [], "questions": []}
        llm = ScriptedLLM([
            draft([step("search", "web_search", "AgentX Research", {"query": "requested subject"})]),
            invalid_clarification,
        ], [evaluation(False), evaluation()])
        session = FakeSession(handler)
        result = await run_instruction("Research the requested subject", registry,
            {"AgentX Research": session}, self.logger,
            settings=self.settings, planner=Planner(registry, llm))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual([call[0] for call in session.calls], ["web_search", "extract_webpage"])
        self.assertEqual(session.calls[1][1], {"url": "https://example.org/evidence"})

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
        self.assertEqual(result["status"], "incomplete")
        self.assertTrue(result["iteration_limit_reached"])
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
        result = await run_instruction("Find flights from Delhi to Dubai on 2 January 2027", registry,
            {"AgentX Travel": session}, self.logger,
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
        llm = ScriptedLLM([p, p], [evaluation(False), evaluation()])
        result = await run_instruction("Calculate", registry, {"AgentX Utilities": session}, self.logger,
            settings=self.settings, planner=Planner(registry, llm))
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(result["status"], "completed", result)
