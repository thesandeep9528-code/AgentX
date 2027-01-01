"""Phase 6 integration tests with real MCP sessions and mocked model/provider responses."""

import asyncio
import json
import sys
import tempfile
import unittest
import uuid
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mcp import StdioServerParameters
from openpyxl import load_workbook

from agent.application_worker import run_job, wait_for_approval
from agent.executor import ExecutionEngine, run_instruction
from agent.planner import Planner
from agent.result_processor import process_result, verified_report
from mcp_client.client import connect_session
from mcp_client.server_manager import connected_servers
from mcp_client.tool_registry import ToolRegistry
from monitoring.event_manager import EventManager
from monitoring.execution_logger import ExecutionLogger, HistoryStore, safe_logger
from services.application_store import ApplicationStore

ROOT = Path(__file__).resolve().parents[1]


def step(identifier, name, server, args, deps=(), execution="sequential"):
    return {"step_id": identifier, "description": name, "tool_name": name, "server_name": server,
            "arguments": args, "depends_on": list(deps), "execution_type": execution}


def ready(steps):
    return {"status": "ready", "objective": "Test objective", "steps": steps, "questions": []}


def result(payload):
    return SimpleNamespace(structuredContent=payload, content=[], isError=False)


class ScriptedModel:
    def __init__(self, plans):
        self.plans = plans

    def complete_json(self, system, user):
        if system.startswith("You are the AgentX planning"):
            return self.plans[json.loads(user)["instruction"]]
        if system.startswith("Evaluate"):
            return {"task_completed": True, "quality_status": "complete", "missing_information": [],
                    "detected_issues": [], "recommended_next_action": "", "confidence": 0.9,
                    "summary": "Evidence collected.", "questions": []}
        return {"response": "The recorded results are available."}


class ApplicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_end_to_end_scenarios(self):
        prefix = "app_test_" + uuid.uuid4().hex
        names = [prefix + ".pdf", prefix + ".xlsx"]
        for name in names:
            self.addCleanup(lambda name=name: (ROOT / "generated_reports" / name).unlink(missing_ok=True))
        plans = {
            "calculate": ready([step("a", "calculate", "AgentX Utilities", {"expression": "6 * 7"})]),
            "research": ready([
                step("a", "web_search", "AgentX Research", {"query": "test topic"}),
                step("b", "extract_webpage", "AgentX Research", {
                    "url": {"$from_step": "a", "path": "/results/0/url"}}, ["a"])]),
            "pdf": ready([
                step("a", "web_search", "AgentX Research", {"query": "test topic"}),
                step("extract", "extract_webpage", "AgentX Research", {
                    "url": {"$from_step": "a", "path": "/results/0/url"}}, ["a"]),
                step("b", "create_pdf", "AgentX Documents", {
                    "content": {"$from_step": "extract", "path": "/text"},
                    "filename": names[0]}, ["extract"])]),
            "excel": ready([step("a", "create_excel", "AgentX Documents", {
                "data": [["Name", "Value"], ["A", 42]], "filename": names[1]})]),
            "parallel": ready([
                step("a", "calculate", "AgentX Utilities", {"expression": "1+2"}, execution="parallel"),
                step("b", "calculate", "AgentX Utilities", {"expression": "3+4"}, execution="parallel")]),
            "ambiguous": {"status": "clarification", "objective": "Find flights", "steps": [],
                          "questions": ["What is your departure city and travel date?"]},
        }
        model = ScriptedModel(plans)
        logger = ExecutionLogger(":memory:")
        self.addCleanup(logger.close)

        class ProviderFixture:
            async def call_tool(self, name, arguments):
                if name == "web_search":
                    return result({"ok": True, "results": [{"title": "Fixture", "url": "https://example.org/"}]})
                return result({"ok": True, "url": arguments["url"],
                               "text": "This fixture provides a complete source sentence for testing."})

        async with connected_servers() as connections:
            self.assertFalse(connections.errors)
            sessions = {**connections.sessions, "AgentX Research": ProviderFixture()}
            planner = Planner(connections.registry, llm=model)
            for instruction in plans:
                with self.subTest(instruction=instruction):
                    execution = await run_instruction(instruction, connections.registry, sessions, logger, planner=planner)
                    if instruction == "ambiguous":
                        self.assertEqual(execution["status"], "clarification")
                        self.assertTrue(execution["questions"])
                        continue
                    self.assertEqual(execution["status"], "completed")
                    processed = process_result(instruction, execution, model)
                    if instruction == "calculate":
                        self.assertEqual(processed["steps"][0]["output_result"]["result"], 42)
                    if instruction in ("pdf", "excel"):
                        self.assertEqual(len(processed["deliverables"]), 1)
                        self.assertTrue(verified_report(processed["deliverables"][0]["path"]))
                    if instruction == "research":
                        self.assertEqual(processed["sources"][0]["url"], "https://example.org/")
        self.assertTrue((ROOT / "generated_reports" / names[0]).read_bytes().startswith(b"%PDF"))
        workbook = load_workbook(ROOT / "generated_reports" / names[1])
        self.assertEqual(workbook.active["B2"].value, 42)
        workbook.close()

    async def test_disconnected_server(self):
        async with connected_servers(modules=["missing_server"]) as connections:
            self.assertIn("missing_server", connections.errors)
            self.assertFalse(connections.sessions)

    async def test_durable_worker_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "app.sqlite3"
            store = ApplicationStore(path)
            job_id = store.create_job("calculate")
            model = ScriptedModel({"calculate": ready([
                step("a", "calculate", "AgentX Utilities", {"expression": "1200 + 2500 + 800"})])})
            logger = safe_logger(ExecutionLogger(path))
            with patch("agent.application_worker.safe_logger", return_value=logger), \
                 patch("agent.llm_client.LLMClient.complete_json", side_effect=model.complete_json):
                await run_job(job_id, store)
            job = store.job(job_id)
            self.assertEqual(job["status"], "completed")
            self.assertEqual(job["result"]["steps"][0]["output_result"]["result"], 4500)
            self.assertEqual(len(HistoryStore(path).invocations(job_id)), 1)

    async def test_explicit_approval_before_real_mcp_action(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            marker = path / "marker.txt"
            store = ApplicationStore(path / "app.sqlite3")
            job_id = store.create_job("Send a test message")
            store.claim(job_id)
            logger = ExecutionLogger(":memory:")
            self.addCleanup(logger.close)
            params = StdioServerParameters(command=sys.executable,
                args=[str(ROOT / "tests" / "fixtures" / "approval_server.py")])
            async with AsyncExitStack() as stack:
                name, tools, session = await connect_session(stack, params)
                registry = ToolRegistry()
                for tool in tools:
                    registry.register(tool)
                p = {"task_id": job_id, "status": "ready", "objective": "Test approval", "questions": [],
                     "steps": [step("a", "send_email", name, {"marker": str(marker)})]}

                denied = await ExecutionEngine(registry, {name: session}, logger).execute_plan(
                    {**p, "task_id": str(uuid.uuid4())})
                self.assertEqual(denied["status"], "failed")
                self.assertFalse(marker.exists())

                async def approve(task, step_id, server, tool, args):
                    return await wait_for_approval(store, job_id, task, step_id, server, tool, args)
                running = asyncio.create_task(ExecutionEngine(registry, {name: session}, logger,
                    approval_handler=approve).execute_plan(p))
                for _ in range(100):
                    requests = store.approvals(job_id)
                    if requests:
                        break
                    await asyncio.sleep(0.05)
                self.assertTrue(requests)
                self.assertFalse(marker.exists())
                self.assertTrue(store.decide(requests[0]["approval_id"], True))
                outcome = await asyncio.wait_for(running, 5)
                self.assertEqual(outcome["status"], "completed")
                self.assertTrue(marker.exists())
                self.assertFalse(store.decide(requests[0]["approval_id"], True))

    def test_missing_or_unsafe_deliverables(self):
        self.assertIsNone(verified_report(ROOT / "missing.pdf"))
        self.assertIsNone(verified_report(ROOT / "README.md"))
        result = process_result("test", {"status": "failed", "error": "Failed", "steps": []})
        self.assertEqual(result["response"], "Failed")

    def test_completed_flight_search_shows_actual_schedule_and_price(self):
        flight = {"step_id": "s1", "server_name": "AgentX Travel", "tool_name": "search_flights",
            "execution_status": "completed", "output_result": {"ok": True, "currency": "USD",
                "flight_results": [{"price": 403, "currency": "USD", "total_duration": 255,
                    "flights": [{"airline": "IndiGo", "flight_number": "6E 1461",
                        "departure_airport": {"id": "DEL", "time": "2027-01-02 07:40"},
                        "arrival_airport": {"id": "DXB", "time": "2027-01-02 10:25"}}]}]}}
        processed = process_result("Find flights", {"status": "completed", "steps": [flight]})
        self.assertIn("IndiGo (6E 1461)", processed["response"])
        self.assertIn("2027-01-02 07:40 DEL → 2027-01-02 10:25 DXB", processed["response"])
        self.assertIn("USD 403", processed["response"])
        self.assertIn("4h 15m", processed["response"])

    def test_simple_calculation_response_does_not_call_openai_again(self):
        calculation = {"step_id": "sum", "server_name": "AgentX Utilities", "tool_name": "calculate",
            "input_arguments": {"expression": "1200 + 2500 + 800"}, "execution_status": "completed",
            "output_result": {"ok": True, "result": 4500}}
        with patch("agent.result_processor.LLMClient") as llm:
            processed = process_result("Calculate the total", {"status": "completed", "steps": [calculation]})
        self.assertIn("1200 + 2500 + 800 = 4500", processed["response"])
        llm.assert_not_called()

    def test_iteration_limited_trip_shows_verified_flights_and_gaps(self):
        flight = {"step_id": "s1", "server_name": "AgentX Travel", "tool_name": "search_flights",
            "input_arguments": {"origin": "DEL", "destination": "DXB", "date": "2027-01-02"},
            "execution_status": "completed", "output_result": {"ok": True, "currency": "USD",
                "flight_results": [{"price": 403, "currency": "USD", "total_duration": 255,
                    "flights": [{"airline": "IndiGo", "flight_number": "6E 1461",
                        "departure_airport": {"id": "DEL", "time": "2027-01-02 07:40"},
                        "arrival_airport": {"id": "DXB", "time": "2027-01-02 10:25"}}]}]}}
        processed = process_result("Trip", {"status": "iteration_limit",
            "summary": "Hotel total could not be verified within collected sources.", "steps": [flight]})
        self.assertIn("IndiGo (6E 1461)", processed["response"])
        self.assertIn("Hotel total could not be verified", processed["response"])

    def test_store_clarification_context_and_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ApplicationStore(Path(directory) / "app.sqlite3")
            parent = store.create_job("Find flights")
            child = store.create_job("Find flights to Dubai", parent, {"questions": ["When?"]})
            self.assertEqual(store.job(child)["parent_id"], parent)
            approval = store.request_approval(child, "s", "server", "payment", {"token": "secret"}, "digest")
            self.assertNotIn("secret", store.approval(approval)["arguments"])
            self.assertTrue(store.decide(approval, False))
            self.assertEqual(store.approval(approval)["status"], "rejected")
