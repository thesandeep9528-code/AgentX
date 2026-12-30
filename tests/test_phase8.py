"""Research unit tests and real MCP document integration. Live network is opt-in."""

import os
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from agent.executor import run_instruction, result_payload
from agent.planner import Planner
from agent.result_processor import render_research_report, process_result
from config import Settings, load_settings
from mcp_client.server_manager import connected_servers
from mcp_servers import research_server
from monitoring.event_manager import EventManager
from monitoring.execution_logger import ExecutionLogger
from services.claim_verifier import verify_claim
from services.research_deduplicator import deduplicate_sources, canonical_url
from services.research_engine import ResearchEngine
from services.source_validator import assess_source
from services.research_storage import compact_output
from test_executor import evaluation, step
from test_phase7 import ScriptedLLM, draft


def sources():
    return [
        {"url": "https://example.org/a", "title": "Source A",
         "text": "The service is available in India. The system supports public research."},
        {"url": "https://example.org/b", "title": "Source B",
         "text": "The service is not available in India. The system supports public research."},
    ]


class ResearchTests(unittest.TestCase):
    def test_claim_support_and_contradiction(self):
        result = verify_claim("The service is available in India.", sources())
        self.assertEqual(result["status"], "Contradicted")
        self.assertEqual(result["supporting"][0]["url"], "https://example.org/a")
        self.assertEqual(result["contradicting"][0]["url"], "https://example.org/b")

    def test_unsupported_and_snippets_never_verified(self):
        result = verify_claim("The service is available in India.",
                              [{"url": "https://example.org", "snippet": "The service is available in India."}])
        self.assertEqual(result["status"], "Not verified")

    def test_duplicates_and_syndication(self):
        text = " ".join(["A detailed original report describes the research findings and their limitations."] * 4)
        unique, duplicates = deduplicate_sources([
            {"url": "https://example.org/a?utm_source=x", "text": text},
            {"url": "https://example.org/a#section", "text": text},
            {"url": "https://example.net/reprint", "text": text}])
        self.assertEqual(len(unique), 2)
        self.assertEqual({d["reason"] for d in duplicates}, {"same_url", "similar_content"})
        self.assertEqual(unique[0]["content_group"], unique[1]["content_group"])
        self.assertEqual(canonical_url("javascript:alert(1)"), "")

    def test_source_assessment_does_not_trust_domain(self):
        result = assess_source({"url": "https://example.gov", "published_at": "2000-01-01",
                                "text": "A source statement."}, "source", "A source statement.")
        self.assertEqual(result["domain_reputation"], "unverified")
        self.assertTrue(result["possibly_outdated"])
        self.assertTrue(result["direct_claim_match"])

    def test_missing_credentials_and_provider_error(self):
        with patch.object(research_server, "load_settings", return_value=Settings()):
            self.assertEqual(research_server.web_search("test")["error"]["code"], "missing_credentials")
        with patch.object(research_server, "load_settings", return_value=Settings(web_search_api_key="test")), \
             patch.object(research_server, "request_json", return_value=(None, {
                 "ok": False, "error": {"code": "http_error", "message": "Provider returned HTTP 429."}})):
            self.assertIn("429", research_server.web_search("test")["error"]["message"])

    def test_multiple_queries_preserve_provider_metadata(self):
        data = {"web": {"results": [{"title": "A", "url": "https://example.org",
                                    "description": "A snippet", "page_age": "2025-01-01"}]}}
        with patch.object(research_server, "load_settings", return_value=Settings(web_search_api_key="test")), \
             patch.object(research_server, "request_json", return_value=(data, None)) as request:
            result = research_server.web_search('["one", "two"]')
        self.assertEqual(request.call_count, 2)
        self.assertEqual(result["results"][1]["query"], "two")
        self.assertEqual(result["results"][0]["published_at"], "2025-01-01")

    def test_inaccessible_and_unsafe_urls(self):
        self.assertFalse(research_server.extract_webpage("http://127.0.0.1")["ok"])
        with patch.object(research_server.socket, "getaddrinfo", side_effect=OSError):
            self.assertEqual(research_server.extract_webpage("https://example.org")["error"]["code"], "fetch_error")

    def test_compact_storage_and_report_attribution(self):
        logger = ExecutionLogger(":memory:")
        self.addCleanup(logger.close)
        from agent.task_memory import TaskMemory
        engine = ResearchEngine("Research service", "task", TaskMemory(logger, "task"), EventManager())
        for i, source in enumerate(sources()):
            engine.observe("extract_webpage", {}, source, str(i))
        report = engine.report()
        self.assertTrue(report["conflicts"])
        pdf = render_research_report(report)
        rows = render_research_report(report, excel=True)
        self.assertIn("https://example.org/a", pdf)
        self.assertTrue(any("https://example.org/b" in row for row in rows))
        compact = compact_output({"canonical_url": "https://example.org/a", "text": "x" * 5000})
        self.assertLess(len(compact["text"]), 5000)
        self.assertTrue(compact["content_ref"])


class ResearchMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_report_over_real_mcp(self):
        root = Path(__file__).resolve().parents[1] / "generated_reports"
        name = "phase8_" + uuid.uuid4().hex
        for ext in (".pdf", ".xlsx"):
            self.addCleanup(lambda ext=ext: (root / (name + ext)).unlink(missing_ok=True))
        logger = ExecutionLogger(":memory:")
        self.addCleanup(logger.close)
        from types import SimpleNamespace
        class ProviderFixture:
            async def call_tool(self, tool, arguments):
                if tool == "web_search":
                    payload = {"ok": True, "results": [{"url": s["url"], "title": s["title"]} for s in sources()]}
                else:
                    payload = {"ok": True, **next(s for s in sources() if s["url"] == arguments["url"])}
                return SimpleNamespace(structuredContent=payload, content=[], isError=False)
        async with connected_servers(modules=["research_server", "document_server"]) as connections:
            self.assertFalse(connections.errors)
            sessions = {**connections.sessions, "AgentX Research": ProviderFixture()}
            steps = [
                step("search", "web_search", "AgentX Research", {"query": "service"}),
                step("a", "extract_webpage", "AgentX Research", {"url": "https://example.org/a"}, ["search"], "parallel"),
                step("b", "extract_webpage", "AgentX Research", {"url": "https://example.org/b"}, ["search"], "parallel"),
                step("pdf", "create_pdf", "AgentX Documents", {"content": "placeholder", "filename": name + ".pdf"},
                     ["a", "b"], "parallel"),
                step("excel", "create_excel", "AgentX Documents", {"data": [["placeholder"]], "filename": name + ".xlsx"},
                     ["a", "b"], "parallel")]
            llm = ScriptedLLM([draft(steps)], [evaluation()])
            result = await run_instruction("Research service and create PDF and Excel", connections.registry,
                sessions, logger, planner=Planner(connections.registry, llm))
        self.assertEqual(result["status"], "completed", result)
        report = result["research_report"]
        self.assertTrue(report["conflicts"])
        self.assertTrue((root / (name + ".pdf")).read_bytes().startswith(b"%PDF"))
        from openpyxl import load_workbook
        workbook = load_workbook(root / (name + ".xlsx"))
        try:
            cells = list(workbook.active.values)
            self.assertTrue(any("https://example.org/a" in row for row in cells))
            self.assertTrue(any("https://example.org/b" in row for row in cells))
        finally:
            workbook.close()
        events = [r[0] for r in logger.db.execute("SELECT event_type FROM event_journal")]
        self.assertIn("research.conflict.detected", events)
        self.assertIn("research.extraction.completed", events)
        self.assertEqual(len(process_result("research", result)["deliverables"]), 2)

    @unittest.skipUnless(os.getenv("AGENTX_LIVE_RESEARCH") == "1", "live network opt-in")
    async def test_live_multiple_public_pages(self):
        from agent.task_memory import TaskMemory
        logger = ExecutionLogger(":memory:")
        self.addCleanup(logger.close)
        engine = ResearchEngine("Research Python", "live", TaskMemory(logger, "live"), EventManager())
        name = "phase8_live_" + uuid.uuid4().hex
        root = Path(__file__).resolve().parents[1] / "generated_reports"
        for ext in (".pdf", ".xlsx"):
            self.addCleanup(lambda ext=ext: (root / (name + ext)).unlink(missing_ok=True))
        async with connected_servers(modules=["research_server", "document_server"]) as connections:
            self.assertFalse(connections.errors)
            session = connections.sessions["AgentX Research"]
            for url in ("https://www.python.org/about/", "https://docs.python.org/3/faq/general.html"):
                result = result_payload(await session.call_tool("extract_webpage", arguments={"url": url}))
                self.assertTrue(result.get("ok"), result)
                self.assertGreater(len(result["text"]), 100)
                engine.observe("extract_webpage", {"url": url}, result, url)
            report = engine.report()
            self.assertEqual(len(report["sources"]), 2)
            self.assertTrue(report["key_findings"])
            documents = connections.sessions["AgentX Documents"]
            for tool, key, ext in (("create_pdf", "content", ".pdf"), ("create_excel", "data", ".xlsx")):
                rendered = render_research_report(report, excel=ext == ".xlsx")
                result = result_payload(await documents.call_tool(tool, arguments={key: rendered, "filename": name + ext}))
                self.assertTrue(result.get("ok"), result)
                self.assertTrue((root / (name + ext)).is_file())
                for source in report["sources"]:
                    url = source["url"]
                    self.assertIn(url, str(rendered))
        from openpyxl import load_workbook
        workbook = load_workbook(root / (name + ".xlsx"))
        try:
            for source in report["sources"]:
                self.assertTrue(any(source["url"] in row for row in workbook.active.values))
        finally:
            workbook.close()

    @unittest.skipUnless(os.getenv("AGENTX_LIVE_RESEARCH") == "1", "live network opt-in")
    async def test_live_company_public_information(self):
        async with connected_servers(modules=["research_server"]) as connections:
            session = connections.sessions["AgentX Research"]
            result = result_payload(await session.call_tool("extract_webpage", arguments={
                "url": "https://www.microsoft.com/en-us/about"}))
            self.assertTrue(result.get("ok"), result)
            self.assertTrue(result.get("text"))

    @unittest.skipUnless(os.getenv("AGENTX_LIVE_RESEARCH") == "1" and load_settings().web_search_api_key,
                         "live search credentials not configured or opt-in disabled")
    async def test_live_brave_search(self):
        async with connected_servers(modules=["research_server"]) as connections:
            session = connections.sessions["AgentX Research"]
            result = result_payload(await session.call_tool("web_search", arguments={"query": "Python programming language"}))
            self.assertTrue(result.get("ok"), result)
            self.assertTrue(result["results"])
