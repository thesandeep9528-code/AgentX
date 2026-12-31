"""Phase 3 planning tests using real MCP discovery and mocked OpenAI responses."""

import asyncio
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from openai import RateLimitError

from agent.llm_client import LLMClient, LLMError
from agent.planner import Planner, validate_plan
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

    def test_invalid_clarification_and_reference(self):
        raw = copy.deepcopy(EXAMPLES[4][1])
        raw["questions"] = []
        with self.assertRaises(ValueError):
            validate_plan(raw, self.registry, 12, "test")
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

    @unittest.skipUnless(load_settings().openai_api_key, "OPENAI_API_KEY not configured")
    def test_live_openai(self):
        async def run():
            discovery = await discover_tools()
            self.assertFalse(discovery.errors)
            result = Planner(discovery.registry).plan("Calculate the total of 1200, 2500 and 800.")
            self.assertEqual(result["status"], "ready")
            self.assertTrue(result["steps"])
        asyncio.run(run())
