"""Phase 3 planning tests using real MCP discovery and mocked OpenAI responses."""

import asyncio
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from openai import APIStatusError, RateLimitError

from agent.llm_client import LLMClient, LLMError, MAX_SYSTEM_CHARS, MAX_USER_CHARS
from agent.planner import Planner, check_references, compact_model_context, validate_plan
from config import Settings, load_settings
from mcp_client.server_manager import discover_tools


def step(identifier, tool, server, arguments, dependencies=(), execution="sequential"):
    return {"step_id": identifier, "description": f"Use {tool}", "tool_name": tool,
            "server_name": "AgentX " + server, "arguments": arguments,
            "depends_on": list(dependencies), "execution_type": execution}


def ready(objective, steps):
    return {"status": "ready", "objective": objective, "steps": steps, "questions": []}


EXAMPLES = [
    ("Find flights from Varanasi to Dubai on 2 January 2027 and prepare a comparison report.",
     ready("Compare flights and prepare a report", [
         step("s1", "search_flights", "Travel", {"origin": "VNS", "destination": "DXB", "date": "2027-01-02"}),
         step("s2", "compare_flights", "Travel", {"flight_results": {"$from_step": "s1", "path": "/flight_results"}}, ["s1"]),
         step("s3", "save_report", "Documents", {"content": {"$from_step": "s2", "path": "/comparisons", "format": "json"}, "filename": "flights.txt"}, ["s2"]),
     ])),
    ("Research 10 GenAI internships in India and create an Excel tracker.",
     ready("Research internships and create a tracker", [
         step("s1", "web_search", "Research", {"query": "10 GenAI internships India"}),
         step("s2", "create_excel", "Documents", {"data": {"$from_step": "s1", "path": "/results", "format": "rows", "fields": ["title", "url", "description"]}, "filename": "internships.xlsx"}, ["s1"]),
     ])),
    ("Calculate the total of 1200, 2500 and 800.",
     ready("Calculate the total", [step("s1", "calculate", "Utilities", {"expression": "1200 + 2500 + 800"})])),
    ("Research five AI startups in India and create a PDF report.",
     ready("Research Indian AI startups and create a PDF", [
         step("s1", "web_search", "Research", {"query": "five AI startups in India"}),
         step("s2", "create_pdf", "Documents", {"content": {"$from_step": "s1", "path": "/results", "format": "json"}, "filename": "startups.pdf"}, ["s1"]),
     ])),
    ("Find the best flights.",
     {"status": "clarification", "objective": "Find flights", "steps": [],
      "questions": ["What are your origin, destination and travel date?"]}),
]


class PlannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        discovery = asyncio.run(discover_tools())
        if discovery.errors:
            raise AssertionError(discovery.errors)
        cls.registry = discovery.registry
        cls.tool_count = len(cls.registry.list_tools())
        cls.flight_search_available = any(tool["tool_name"] == "search_flights"
                                          for tool in cls.registry.list_tools())

    def test_real_discovery_and_examples(self):
        self.assertIn(len(self.registry.list_tools()), (14, 15, 16))
        for instruction, draft in EXAMPLES:
            with self.subTest(instruction=instruction):
                if instruction.startswith("Find flights") and not self.flight_search_available:
                    self.assertNotIn("search_flights", {tool["tool_name"] for tool in self.registry.list_tools()})
                    continue
                llm = MagicMock()
                llm.complete_json.return_value = copy.deepcopy(draft)
                result = Planner(self.registry, llm=llm).plan(instruction)
                self.assertTrue(result["task_id"])
                payload = json.loads(llm.complete_json.call_args.args[1])
                self.assertEqual(len(payload["available_tools"]), self.tool_count)
                self.assertEqual(payload["instruction"], instruction)
                self.assertEqual(result["status"], draft["status"])

    def test_reject_invalid_plans(self):
        base = EXAMPLES[2][1]
        for change in (
            {"tool_name": "invented"}, {"server_name": "Unknown"},
            {"arguments": {"expression": 42}}, {"arguments": {"expression": "1", "extra": 1}},
            {"arguments": {"expression": "flight_cost + hotel_cost"}},
            {"depends_on": ["missing"]}, {"depends_on": ["s1"]},
            {"arguments": {"expression": {"$from_step": "missing", "path": "/result"}}},
        ):
            with self.subTest(change=change):
                raw = copy.deepcopy(base)
                raw["steps"][0].update(change)
                with self.assertRaises(ValueError):
                    validate_plan(raw, self.registry, 12, "test")

    def test_cycles_parallel_and_limit(self):
        a = step("a", "calculate", "Utilities", {"expression": "1"})
        b = step("b", "calculate", "Utilities", {"expression": "2"})
        a["execution_type"] = b["execution_type"] = "parallel"
        validate_plan(ready("Independent", [a, b]), self.registry, 2, "test")
        with self.assertRaises(ValueError):
            validate_plan(ready("Limit", [a, b]), self.registry, 1, "test")
        a["depends_on"], b["depends_on"] = ["b"], ["a"]
        with self.assertRaisesRegex(ValueError, "Cyclic"):
            validate_plan(ready("Cycle", [a, b]), self.registry, 2, "test")

    def test_execution_type_is_derived_from_dependencies(self):
        a = step("a", "calculate", "Utilities", {"expression": "1"})
        b = step("b", "calculate", "Utilities", {"expression": "2"})
        result = validate_plan(ready("Independent calculations", [a, b]), self.registry, 2, "test")
        self.assertEqual([item["execution_type"] for item in result["steps"]], ["parallel", "parallel"])
        a["execution_type"] = "parallel"
        result = validate_plan(ready("Single calculation", [a]), self.registry, 2, "test")
        self.assertEqual(result["steps"][0]["execution_type"], "sequential")

    def test_trip_planner_drops_ungrounded_total_calculation(self):
        raw = ready("Plan a trip", [
            step("hotel", "web_search", "Research", {"query": "budget Dubai hotels"}),
            step("total", "calculate", "Utilities", {"expression": "180 + 200 + 350 + 300"}, ["hotel"]),
        ])
        llm = MagicMock()
        llm.complete_json.return_value = raw
        result = Planner(self.registry, llm=llm).plan("Plan a 3-day Dubai trip")
        self.assertEqual([item["tool_name"] for item in result["steps"]], ["web_search"])

    def test_total_budget_suppresses_hotel_allocation_question(self):
        clarification = {"status": "clarification", "objective": "Plan a trip", "steps": [],
                         "questions": ["How much should I allocate to hotels?"]}
        llm = MagicMock()
        llm.complete_json.side_effect = [copy.deepcopy(clarification), copy.deepcopy(EXAMPLES[2][1])]
        result = Planner(self.registry, llm=llm).plan(
            "Plan a 3-day Dubai trip from Delhi with budget hotels; my total trip budget is 50000 rupee.",
            {"previous_context": {"clarification_answer": "INR 50,000 for the whole trip"}})
        self.assertEqual(result["status"], "ready")
        self.assertEqual(llm.complete_json.call_count, 2)
        self.assertIn("total trip budget is already known", llm.complete_json.call_args.args[1])

    def test_total_budget_keeps_genuinely_missing_date_question(self):
        draft = {"status": "clarification", "objective": "Plan a trip", "steps": [],
                 "questions": ["What travel date should I use?",
                               "How much do you want to spend on the hotel?"]}
        llm = MagicMock()
        llm.complete_json.return_value = draft
        result = Planner(self.registry, llm=llm).plan(
            "Plan a Dubai trip from Delhi; total budget INR 50,000.")
        self.assertEqual(result["questions"], ["What travel date should I use?"])
        self.assertEqual(llm.complete_json.call_count, 1)

    def test_trip_followup_does_not_repeat_optional_weather_preference(self):
        clarification = {"status": "clarification", "objective": "Plan a Dubai trip", "steps": [],
                         "questions": ["Would you like specific weather conditions during your stay, or is general weather information sufficient?"]}
        ready_plan = ready("Plan the trip with general weather information", [
            step("s1", "web_search", "Research", {"query": "Dubai weather January 2027"})])
        llm = MagicMock()
        llm.complete_json.side_effect = [copy.deepcopy(clarification), copy.deepcopy(ready_plan)]
        instruction = ("Plan a 3-day Dubai trip with flights from Delhi, budget hotels and weather. "
                       "Clarification: no any specific. Clarification: 2 Jan 2027")
        result = Planner(self.registry, llm=llm).plan(instruction)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(llm.complete_json.call_count, 2)
        self.assertIn("general weather information", llm.complete_json.call_args.args[1])

    def test_trip_followup_uses_defaults_for_optional_expense_and_activity_questions(self):
        clarification = {"status": "clarification", "objective": "Estimate the trip", "steps": [],
                         "questions": [
                             "What specific expenses should I include in the estimated total cost?",
                             "Do you have specific activities or attractions in mind?",
                         ]}
        ready_plan = ready("Estimate the trip within the supplied budget", [
            step("s1", "web_search", "Research", {"query": "Dubai budget hotels flights local transit"})])
        llm = MagicMock()
        llm.complete_json.side_effect = [copy.deepcopy(clarification), copy.deepcopy(ready_plan)]
        instruction = ("Plan a 3-day Dubai trip from Delhi, include flights, budget hotels, weather, "
                       "activities and estimated total expense. My total trip budget is INR 50,000. "
                       "Clarification: 2 January 2027; no specific activities, use your judgment.")

        result = Planner(self.registry, llm=llm).plan(instruction)

        self.assertEqual(result["status"], "ready")
        self.assertEqual(llm.complete_json.call_count, 2)
        correction = json.loads(llm.complete_json.call_args.args[1])["correction"]
        self.assertIn("Use sensible defaults", correction)

    def test_prior_tool_context_is_bounded_before_openai_request(self):
        context = {"available_prior_steps": {"s1": {"output_result": {
            "text": "page text " * 5000,
            "results": [{"title": f"Hotel {i}", "description": "hotel details " * 500}
                        for i in range(20)]}}}}
        compacted = compact_model_context(context)
        serialized = json.dumps(compacted, ensure_ascii=False)
        self.assertLess(len(serialized), 25_000)
        self.assertIn("[excerpt]", serialized)
        self.assertIn("items omitted", serialized)

    def test_flight_date_is_required_and_never_guessed_from_today(self):
        if not self.flight_search_available:
            self.skipTest("Flight tool is not configured")
        flight = ready("Plan the trip", [step("flight", "search_flights", "Travel", {
            "origin": "DEL", "destination": "DXB", "date": "2027-01-01"})])
        llm = MagicMock()
        llm.complete_json.return_value = flight
        missing = Planner(self.registry, llm=llm).plan(
            "Plan a 3-day Dubai trip from Delhi with budget hotels, total budget INR 50,000.")
        self.assertEqual(missing["status"], "clarification")
        self.assertIn("travel date", missing["questions"][0])
        dated = Planner(self.registry, llm=llm).plan(
            "Plan a 3-day Dubai trip from Delhi on 2 January 2027 within total budget INR 50,000.")
        self.assertEqual(dated["status"], "ready")

    def test_invalid_clarification_and_reference(self):
        raw = copy.deepcopy(EXAMPLES[4][1])
        raw["questions"] = []
        with self.assertRaises(ValueError):
            validate_plan(raw, self.registry, 12, "test")
        with self.assertRaisesRegex(ValueError, "structured step reference"):
            check_references("${s1.results.date}", ["s1"])
        raw = copy.deepcopy(EXAMPLES[1][1])
        raw["steps"][1]["arguments"]["data"]["format"] = "invalid"
        with self.assertRaises(ValueError):
            validate_plan(raw, self.registry, 12, "test")


class LLMTests(unittest.TestCase):
    def test_missing_key(self):
        with self.assertRaisesRegex(LLMError, "OPENAI_API_KEY"):
            LLMClient(Settings()).complete_json("system", "user")

    @patch("agent.llm_client.OpenAI")
    def test_sdk_json(self, sdk):
        client = sdk.return_value.__enter__.return_value
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"status":"ready"}'))])
        result = LLMClient(Settings(openai_api_key="test", model_name="test-model")).complete_json("system", "user")
        self.assertEqual(result, {"status": "ready"})
        self.assertEqual(client.chat.completions.create.call_args.kwargs["model"], "test-model")
        self.assertEqual(client.chat.completions.create.call_args.kwargs["response_format"], {"type": "json_object"})

    @patch("agent.llm_client.OpenAI")
    def test_oversized_context_is_compacted_before_request(self, sdk):
        client = sdk.return_value.__enter__.return_value
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"status":"ready"}'))])
        payload = {
            "instruction": "Plan a three day trip to Dubai",
            "available_tools": [{"tool_name": f"tool_{i}", "description": "Use this tool. " * 200}
                                for i in range(30)],
            "history": [{"content": "previous tool response " * 100_000} for _ in range(8)],
        }
        LLMClient(Settings(openai_api_key="test")).complete_json(
            "System prompt " * 10_000, json.dumps(payload))
        messages = client.chat.completions.create.call_args.kwargs["messages"]
        self.assertLessEqual(len(messages[0]["content"]), MAX_SYSTEM_CHARS)
        self.assertLessEqual(len(messages[1]["content"]), MAX_USER_CHARS)
        self.assertEqual(json.loads(messages[1]["content"])["instruction"], payload["instruction"])

    @patch("agent.llm_client.OpenAI")
    def test_invalid_json(self, sdk):
        sdk.return_value.__enter__.return_value.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="invalid"))])
        with self.assertRaisesRegex(LLMError, "invalid JSON"):
            LLMClient(Settings(openai_api_key="test")).complete_json("system", "user")

    @patch("agent.llm_client.OpenAI")
    def test_rate_limit_is_sanitized(self, sdk):
        response = MagicMock(status_code=429, headers={})
        sdk.return_value.__enter__.return_value.chat.completions.create.side_effect = RateLimitError(
            "sensitive provider detail", response=response, body=None)
        with self.assertRaisesRegex(LLMError, "rate limit") as error:
            LLMClient(Settings(openai_api_key="test")).complete_json("system", "user")
        self.assertNotIn("sensitive", str(error.exception))

    @patch("agent.llm_client.OpenAI")
    def test_http_error_detail_is_included_without_secrets(self, sdk):
        response = MagicMock(status_code=400, headers={}, request=MagicMock())
        sdk.return_value.__enter__.return_value.chat.completions.create.side_effect = APIStatusError(
            "Invalid model value sk-abcdefgh12345678", response=response,
            body={"error": {"message": "Invalid model value sk-abcdefgh12345678"}})
        with self.assertRaisesRegex(LLMError, "HTTP 400") as error:
            LLMClient(Settings(openai_api_key="test")).complete_json("system", "user")
        self.assertIn("Invalid model value", str(error.exception))
        self.assertNotIn("sk-abcdefgh12345678", str(error.exception))

    @unittest.skipUnless(load_settings().openai_api_key, "OPENAI_API_KEY not configured")
    def test_live_openai(self):
        async def run():
            discovery = await discover_tools()
            self.assertFalse(discovery.errors)
            result = Planner(discovery.registry).plan("Calculate the total of 1200, 2500 and 800.")
            self.assertEqual(result["status"], "ready")
            self.assertTrue(result["steps"])
        asyncio.run(run())
