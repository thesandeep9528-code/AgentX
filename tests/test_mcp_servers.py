"""Phase 2 unit and real stdio protocol tests."""

import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from openpyxl import load_workbook

from config import Settings
from mcp_client.server_manager import connected_servers
from mcp_servers import document_server as documents
from mcp_servers import research_server as research
from mcp_servers import travel_server as travel
from mcp_servers import utility_server as utility
from mcp_servers import common

ROOT = Path(__file__).resolve().parents[1]


class ResearchTests(unittest.TestCase):
    @patch.object(research, "load_settings", return_value=Settings())
    def test_missing_key(self, _):
        self.assertEqual(research.web_search("weather")["error"]["code"], "missing_credentials")

    @patch.object(research, "load_settings", return_value=Settings(web_search_api_key="test"))
    @patch.object(research, "request_json")
    def test_search_provider(self, request, _):
        request.return_value = ({"web": {"results": [{"title": "Result", "url": "https://example.org"}]}}, None)
        self.assertEqual(research.web_search("query")["results"][0]["title"], "Result")
        request.return_value = (None, {"ok": False, "error": {"code": "http_error"}})
        self.assertFalse(research.web_search("query")["ok"])

    @patch.object(research, "load_settings", return_value=Settings(tavily_api_key="test"))
    @patch.object(research, "request_json")
    def test_tavily_provider(self, request, _):
        request.return_value = ({"results": [{"title": "Result", "url": "https://example.org",
            "content": "Evidence snippet", "published_date": "2026-12-30"}]}, None)
        result = research.web_search("query")
        self.assertEqual(result["results"][0]["snippet"], "Evidence snippet")
        self.assertEqual(request.call_args.args[:2], ("POST", "https://api.tavily.com/search"))
        self.assertEqual(request.call_args.kwargs["json"]["api_key"], "test")

    def test_extract_and_summary(self):
        self.assertFalse(research.extract_webpage("http://127.0.0.1")["ok"])
        self.assertFalse(research.extract_webpage("https://127.0.0.1")["ok"])
        self.assertEqual(research.summarize_sources("One. Two. Three. Four.")["summary"], "One. Two. Three.")
        self.assertFalse(research.summarize_sources(" ")["ok"])
        parser = research.TextParser()
        parser.feed("<p>Hello</p><script>hidden</script><p>World</p>")
        self.assertEqual(parser.parts, ["Hello", "World"])


class TravelTests(unittest.TestCase):
    @patch.object(travel, "load_settings", return_value=Settings())
    def test_missing_credentials(self, _):
        self.assertEqual(travel.search_flights("JFK", "LHR", "2099-01-01")["error"]["code"], "missing_credentials")
        self.assertEqual(travel.get_airline_details("BA")["error"]["code"], "missing_credentials")

    def test_validation_and_comparison(self):
        self.assertFalse(travel.search_flights("BAD!", "LHR", "2099-01-01")["ok"])
        self.assertFalse(travel.search_flights("JFK", "LHR", "2000-01-01")["ok"])
        self.assertFalse(travel.search_flights("JFK", "LHR", "2028-02-30")["ok"])
        offers = [{"price": {"total": "20", "currency": "USD"}}, {"price": {"total": "10", "currency": "USD"}}]
        self.assertEqual(travel.compare_flights(offers)["comparisons"]["USD"][0], offers[1])
        google_offers = [{"price": 200, "currency": "USD"}, {"price": 100, "currency": "USD"}]
        self.assertEqual(travel.compare_flights(google_offers)["comparisons"]["USD"][0], google_offers[1])
        self.assertFalse(travel.compare_flights([{"price": {"total": "NaN", "currency": "USD"}}])["ok"])
        self.assertFalse(travel.get_airline_details("invalid")["ok"])

    @patch.object(travel, "load_settings", return_value=Settings(serpapi_key="test-serpapi-secret"))
    @patch.object(travel, "request_json")
    def test_serpapi_requests_and_real_result_fields(self, request, _):
        request.return_value = ({"search_parameters": {"currency": "USD"},
            "best_flights": [{"price": 420, "airline_logo": "https://example.org/logo.png",
                "flights": [{"airline": "Example Air"}],
                "booking_options": [{"booking_url": "https://example.org/book"}]}],
            "other_flights": []}, None)
        result = travel.search_flights("JFK", "LHR", "2099-01-01")
        self.assertEqual(result["flight_results"][0]["price"], 420)
        self.assertEqual(result["flight_results"][0]["flights"][0]["airline"], "Example Air")
        self.assertEqual(result["flight_results"][0]["booking_options"][0]["booking_url"],
                         "https://example.org/book")
        self.assertEqual(request.call_args.args[:2], ("GET", travel.SERPAPI_URL))
        params = request.call_args.kwargs["params"]
        self.assertEqual(params["engine"], "google_flights")
        self.assertEqual(params["departure_id"], "JFK")
        self.assertEqual(params["arrival_id"], "LHR")
        self.assertEqual(params["outbound_date"], "2099-01-01")
        self.assertEqual(params["type"], 2)
        self.assertEqual(params["api_key"], "test-serpapi-secret")

    @patch.object(travel, "load_settings", return_value=Settings(serpapi_key="configured"))
    @patch.object(travel, "request_json", return_value=(None, {
        "ok": False, "error": {"code": "http_error", "message": "Provider returned HTTP 429."}}))
    def test_serpapi_limit_error_is_safe(self, _request, _settings):
        result = travel.search_flights("JFK", "LHR", "2099-01-01")
        self.assertEqual(result["error"]["code"], "rate_limited")
        self.assertNotIn("configured", str(result))

    @patch.object(travel, "load_settings", return_value=Settings(amadeus_client_id="client",
                                                                  amadeus_client_secret="secret"))
    @patch.object(travel, "request_json")
    def test_amadeus_airline_lookup_remains_optional(self, request, _):
        request.side_effect = [({"access_token": "token"}, None), ({"data": [{"iataCode": "BA"}]}, None)]
        self.assertEqual(travel.get_airline_details("BA")["airlines"][0]["iataCode"], "BA")
        self.assertIn("/v1/reference-data/airlines", request.call_args.args[1])


class DocumentTests(unittest.TestCase):
    def test_real_files_and_paths(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(documents, "REPORTS", Path(directory)):
            self.assertTrue(documents.create_pdf("Hello <world>", "sample")["ok"])
            self.assertTrue((Path(directory) / "sample.pdf").read_bytes().startswith(b"%PDF"))
            self.assertTrue(documents.create_excel([["Name", "Value"], ["A", 2]], "sheet")["ok"])
            book = load_workbook(Path(directory) / "sheet.xlsx")
            self.assertEqual(book.active["B2"].value, 2)
            book.close()
            self.assertTrue(documents.save_report("Hello", "report")["ok"])
            self.assertEqual((Path(directory) / "report.txt").read_text(), "Hello")
            self.assertFalse(documents.save_report("bad", "../escape")["ok"])
            self.assertFalse(documents.save_report("overwrite", "report")["ok"])

    def test_inspect_document_through_tool(self):
        from services.document_processor import store_upload, ROOT
        import shutil
        task_id = uuid.uuid4().hex
        saved = store_upload(task_id, "notes.txt", b"Hello document extraction with evidence.")
        self.addCleanup(lambda: shutil.rmtree(ROOT / task_id, ignore_errors=True))
        inspected = documents.inspect_document(task_id, saved["document_id"])
        self.assertTrue(inspected["ok"])
        self.assertEqual(inspected["chunks"][0]["text"], "Hello document extraction with evidence.")
        self.assertFalse(documents.inspect_document(uuid.uuid4().hex, saved["document_id"])["ok"])


class UtilityTests(unittest.TestCase):
    def test_tools(self):
        self.assertEqual(utility.calculate("(2 + 3) * 4")["result"], 20)
        for expression in ("__import__('os')", "1/0", "2**100000", "not math"):
            self.assertFalse(utility.calculate(expression)["ok"])
        self.assertIn("date", utility.get_current_date())
        self.assertIn('"a": 1', utility.format_data({"a": 1})["formatted"])

    def test_http_client_does_not_log_serpapi_request_urls(self):
        self.assertGreaterEqual(common.logging.getLogger("httpx").getEffectiveLevel(),
                                common.logging.WARNING)


class OptionalTravelDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_provider_credentials_disables_only_dependent_tools(self):
        with patch("mcp_client.server_manager.load_settings", return_value=Settings()):
            async with connected_servers() as connections:
                self.assertFalse(connections.errors)
                self.assertIn("travel_server", connections.unavailable)
                self.assertIn("SERPAPI_KEY", connections.unavailable["travel_server"])
                self.assertIn("Amadeus credentials", connections.unavailable["travel_server"])
                self.assertIn("AgentX Travel", connections.sessions)
                self.assertEqual(set(connections.sessions), {
                    "AgentX Research", "AgentX Documents", "AgentX Utilities", "AgentX Travel"})
                listed = connections.registry.list_tools()
                self.assertEqual(len(listed), 14)
                self.assertEqual({tool["tool_name"] for tool in listed
                                  if tool["server_name"] == "AgentX Travel"}, {"compare_flights"})


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_servers(self):
        tools = {
            "research": ("web_search", "extract_webpage", "summarize_sources"),
            "travel": ("search_flights", "compare_flights", "get_airline_details"),
            "document": ("create_pdf", "create_excel", "save_report", "inspect_document",
                         "search_document", "extract_document_data", "compare_documents_tool"),
            "utility": ("calculate", "get_current_date", "format_data"),
        }
        prefix = "protocol_test_" + uuid.uuid4().hex
        calls = {
            "research": [("web_search", {"query": "test"}, False),
                         ("extract_webpage", {"url": "http://127.0.0.1"}, False),
                         ("summarize_sources", {"content": "One. Two."}, True)],
            "travel": [("search_flights", {"origin": "JFK", "destination": "LHR", "date": "2099-01-01"}, False),
                       ("compare_flights", {"flight_results": []}, True),
                       ("get_airline_details", {"airline": "BA"}, False)],
            "document": [("create_pdf", {"content": "Test", "filename": prefix}, True),
                         ("create_excel", {"data": [["Test", 1]], "filename": prefix}, True),
                         ("save_report", {"content": "Test", "filename": prefix}, True),
                         ("inspect_document", {"task_id": uuid.uuid4().hex, "document_id": uuid.uuid4().hex}, False)],
            "utility": [("calculate", {"expression": "2 + 3"}, True),
                        ("get_current_date", {}, True), ("format_data", {"data": {"a": 1}}, True)],
        }
        self.addCleanup(lambda: [(ROOT / "generated_reports" / (prefix + ext)).unlink(missing_ok=True)
                                 for ext in (".pdf", ".xlsx", ".txt")])
        for name, expected in tools.items():
            with self.subTest(server=name):
                env = dict(os.environ)
                for key in ("WEB_SEARCH_API_KEY", "TAVILY_API_KEY", "SERPAPI_KEY",
                            "AMADEUS_CLIENT_ID", "AMADEUS_CLIENT_SECRET"):
                    env[key] = ""
                params = StdioServerParameters(command=sys.executable,
                    args=["-m", f"mcp_servers.{name}_server"], cwd=str(ROOT), env=env)
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        listing = await session.list_tools()
                        self.assertEqual({t.name for t in listing.tools}, set(expected))
                        self.assertTrue(all(t.description for t in listing.tools))
                        for tool, arguments, expected_ok in calls[name]:
                            result = await session.call_tool(tool, arguments)
                            self.assertFalse(result.isError, tool)
                            self.assertEqual(result.structuredContent["ok"], expected_ok, tool)
