"""Organize actual MCP research results and prepare evidence-bound deliverables."""

import json

from monitoring.event_manager import utc_now
from .claim_verifier import extract_claims, verify_claim
from .research_deduplicator import canonical_url, deduplicate_sources, similarity
from .research_storage import archive_text
from .source_validator import assess_source


class ResearchEngine:
    def __init__(self, objective, task_id, memory, events):
        self.objective, self.task_id = objective, task_id
        self.memory, self.events = memory, events
        self.sources, self.queries, self.failures = [], [], []
        self.questions = [objective]
        self.started = False
        self.expected = False

    def event(self, kind, **data):
        self.events.emit("research." + kind, self.task_id, **data)

    def invocation_started(self, tool, arguments, step_id):
        if not self.started:
            self.started = True
            self.event("started", status="running")
            self.memory.record("research_question", {"objective": self.objective, "timestamp": utc_now()})
        if tool == "web_search":
            query = arguments.get("query", "")
            try:
                queries = json.loads(query) if query.startswith("[") else [query]
            except ValueError:
                queries = [query]
            if not isinstance(queries, list):
                queries = [query]
            self.queries.extend(queries)
            for q in queries:
                if isinstance(q, str) and q not in self.questions:
                    self.questions.append(q)
                    self.memory.record("research_question", {"question": q, "timestamp": utc_now()})
            self.memory.record("research_query", {"queries": queries, "timestamp": utc_now()})
            self.event("search.executed", step_id=step_id, input_summary=arguments)
        elif tool == "extract_webpage":
            self.event("extraction.started", step_id=step_id, input_summary=arguments)

    def observe(self, tool, arguments, payload, step_id, error=None):
        stamp = utc_now()
        if error:
            if tool == "extract_webpage":
                item = {"url": arguments.get("url"), "error": error, "timestamp": stamp}
                self.failures.append(item)
                self.memory.record("research_extraction_failure", item)
                self.event("source.inaccessible", step_id=step_id, error_message=error, input_summary=item)
            return
        if not isinstance(payload, dict):
            return
        if tool == "web_search":
            incoming = [{**r, "retrieved_at": stamp, "text": ""} for r in payload.get("results", [])
                        if isinstance(r, dict) and canonical_url(r.get("url", ""))]
            self.sources, duplicates = deduplicate_sources(self.sources + incoming)
            self.event("search.results", step_id=step_id, status="completed",
                       output_summary={"count": len(incoming), "duplicates": len(duplicates)})
        elif tool == "extract_webpage":
            url = canonical_url(payload.get("canonical_url") or payload.get("url", ""))
            text = payload.get("text")
            if not url or not isinstance(text, str) or not text.strip():
                self.event("source.rejected", step_id=step_id, status="rejected")
                return
            entry = {**payload, "canonical_url": url, "retrieved_at": stamp,
                     "content_ref": archive_text(text), "extracted": True}
            self.sources = [s for s in self.sources if canonical_url(s.get("url", "")) !=
                            canonical_url(payload.get("url", "")) and s.get("canonical_url") != url]
            self.sources.append(entry)
            self.sources, duplicates = deduplicate_sources(self.sources)
            self.event("extraction.completed", step_id=step_id, status="completed",
                       output_summary={"url": url, "content_ref": entry["content_ref"]})
        else:
            return
        self.memory.record("research_sources", {"sources": [self.metadata(s) for s in self.sources],
                                               "duplicates": duplicates, "timestamp": stamp})

    @staticmethod
    def metadata(source):
        return {k: v for k, v in source.items() if k != "text"}

    def report(self):
        extracted = [s for s in self.sources if s.get("text")]
        claims = extract_claims(extracted, limit=100)
        claims.sort(key=lambda c: similarity(c, self.objective), reverse=True)
        verified = [verify_claim(c, extracted) for c in claims[:20]]
        assessments = []
        for source in self.sources:
            assessment = assess_source(source, self.objective)
            assessment["supported_claims"] = [v["claim"] for v in verified
                if any(r["url"] == source.get("url") for r in v["supporting"])]
            assessments.append(assessment)
        findings = [v["claim"] for v in verified if v["status"] == "Supported"]
        conflicts = [v for v in verified if v["status"] == "Contradicted"]
        return {"objective": self.objective, "executive_summary": " ".join(findings[:3]) or
                "No directly supported findings have been collected.",
                "key_findings": findings, "claims": verified, "sources": [self.metadata(s) for s in self.sources],
                "questions": self.questions,
                "assessments": assessments, "conflicts": conflicts, "queries": self.queries,
                "limitations": ["Text matching establishes attribution, not independent truth.",
                                "Search snippets are unverified until a page is extracted.",
                                "Similar or syndicated pages may share an original source."],
                "failed_extractions": self.failures,
                "conclusion": "Findings are limited to the collected evidence."}

    def context(self):
        report = self.report()
        return {"questions": self.questions, "queries": self.queries,
                "sources": report["sources"], "claims": report["claims"],
                "has_extracted_evidence": any(s.get("text") for s in self.sources),
                "failed_extractions": self.failures,
                "gaps": ["Extract relevant source pages before relying on search snippets."] if
                not any(s.get("text") for s in self.sources) else
                ["Resolve contradictory claims where possible."] if report["conflicts"] else []}

    def deliverable(self, tool):
        report = self.report()
        if not report["key_findings"]:
            raise ValueError("Research reports require extracted supporting evidence.")
        from agent.result_processor import render_research_report
        return render_research_report(report, excel=tool == "create_excel")

    def finish(self):
        report = self.report()
        self.memory.record("research_verification", {"claims": report["claims"], "timestamp": utc_now()})
        self.event("claims.verified", status="completed", output_summary={"count": len(report["claims"])})
        if report["conflicts"]:
            self.event("conflict.detected", status="detected", output_summary=report["conflicts"])
        self.event("completed", status="completed", output_summary={"sources": len(self.sources)})
        return report
