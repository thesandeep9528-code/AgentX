"""Research tools using Tavily or Brave Search and public webpage extraction."""

import http.client
import ipaddress
import json
import socket
import ssl
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from mcp.server.fastmcp import FastMCP

from config import load_settings
from .common import failure, request_json, success

mcp = FastMCP("AgentX Research")


class TextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []
        self.title = ""
        self.in_title = False
        self.canonical = None
        self.metadata = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag == "link" and "canonical" in (attrs.get("rel") or "").lower().split():
            self.canonical = attrs.get("href")
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key in {"author", "article:published_time", "date", "og:title", "description"}:
                self.metadata[key] = (attrs.get("content") or "")[:500]
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag in {"script", "style", "noscript"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if self.in_title:
            self.title += data.strip() + " "
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


class PublicHTTPSConnection(http.client.HTTPSConnection):
    """Connect to the validated address while verifying the original TLS hostname."""
    def __init__(self, host, address):
        super().__init__(host, timeout=15, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        sock = socket.create_connection((self.address, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


@mcp.tool(structured_output=True, description="Search the configured Tavily or Brave provider for one query or a JSON array of up to five queries. Returns provider results.")
def web_search(query: str) -> dict[str, object]:
    if not query.strip() or len(query) > 2200:
        return failure("invalid_query", "Provide a query or a JSON array of up to five queries.")
    settings = load_settings()
    tavily_key = settings.tavily_api_key
    brave_key = settings.web_search_api_key
    if not tavily_key and not brave_key:
        return failure("missing_credentials", "Configure TAVILY_API_KEY or WEB_SEARCH_API_KEY.")
    try:
        queries = json.loads(query) if query.lstrip().startswith("[") else [query]
    except ValueError:
        return failure("invalid_query", "Invalid query array.")
    if not isinstance(queries, list) or not 1 <= len(queries) <= 5 or any(
        not isinstance(q, str) or not q.strip() or len(q) > 400 for q in queries
    ):
        return failure("invalid_query", "Provide up to five nonempty queries.")
    results, errors = [], []
    for q in dict.fromkeys(queries):
        if tavily_key:
            data, error = request_json("POST", "https://api.tavily.com/search",
                json={"api_key": tavily_key, "query": q, "search_depth": "basic", "max_results": 10})
            provider_results = data.get("results", []) if data else []
            mapped_results = [{"title": r.get("title"), "url": r.get("url"),
                "description": r.get("content"), "snippet": r.get("content"),
                "published_at": r.get("published_date"), "query": q}
                for r in provider_results if isinstance(r, dict)]
        else:
            data, error = request_json("GET", "https://api.search.brave.com/res/v1/web/search",
                params={"q": q}, headers={"X-Subscription-Token": brave_key, "Accept": "application/json"})
            provider_results = data.get("web", {}).get("results", []) if data else []
            mapped_results = [{"title": r.get("title"), "url": r.get("url"),
                "description": r.get("description"), "snippet": r.get("description"),
                "published_at": r.get("page_age") or r.get("age"), "query": q}
                for r in provider_results if isinstance(r, dict)]
        if error:
            errors.append({"query": q, "error": error.get("error")})
            continue
        results.extend(mapped_results)
    if errors and not results:
        return {"ok": False, "error": errors[0]["error"] or {"code": "provider_error", "message": "Search failed."}}
    return success(results=results, query_errors=errors)


@mcp.tool(structured_output=True, description="Extract text from a public HTTPS webpage, with bounded downloads and redirects.")
def extract_webpage(url: str) -> dict[str, object]:
    try:
        for _ in range(4):
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                    or parsed.password or parsed.port not in (None, 443)):
                return failure("invalid_url", "Use a public HTTPS URL on port 443.")
            host = parsed.hostname
            addresses = {item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
            if not addresses or any(not ipaddress.ip_address(a).is_global for a in addresses):
                return failure("invalid_url", "Private and non-public addresses are not allowed.")
            conn = PublicHTTPSConnection(host, sorted(addresses)[0])
            try:
                path = parsed.path or "/"
                if parsed.query:
                    path += "?" + parsed.query
                conn.request("GET", path, headers={"User-Agent": "AgentX/1.0", "Accept": "text/html,text/plain"})
                response = conn.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location:
                        return failure("http_error", "Redirect has no location.")
                    url = urljoin(url, location)
                    continue
                if response.status != 200:
                    return failure("http_error", f"Webpage returned HTTP {response.status}.")
                content_type = response.getheader("Content-Type", "").lower()
                if not any(t in content_type for t in ("text/html", "text/plain", "application/xhtml+xml")):
                    return failure("invalid_content", "Expected HTML or plain text.")
                raw = response.read(1_000_001)
                if len(raw) > 1_000_000:
                    return failure("too_large", "Webpage exceeds the 1 MB limit.")
                text = raw.decode("utf-8", errors="replace")
                if "html" in content_type:
                    parser = TextParser()
                    parser.feed(text)
                    text = " ".join(parser.parts)
                    canonical = urljoin(url, parser.canonical) if parser.canonical else url
                    if (urlsplit(canonical).scheme != "https" or urlsplit(canonical).hostname != host
                            or urlsplit(canonical).username or urlsplit(canonical).password):
                        canonical = url
                    return success(url=url, canonical_url=canonical, text=text[:100_000],
                        title=parser.title.strip() or parser.metadata.get("og:title"),
                        author=parser.metadata.get("author"),
                        published_at=parser.metadata.get("article:published_time") or parser.metadata.get("date"),
                        description=parser.metadata.get("description"), truncated=len(text) > 100_000)
                return success(url=url, canonical_url=url, text=text[:100_000], truncated=len(text) > 100_000)
            finally:
                conn.close()
        return failure("redirect_limit", "Too many redirects.")
    except (ValueError, OSError, http.client.HTTPException, UnicodeError):
        return failure("fetch_error", "Unable to retrieve the webpage.")


@mcp.tool(structured_output=True, description="Produce a short extractive summary without an AI service. The content argument must be a string containing source text or JSON-serialized source objects, not a structured list argument.")
def summarize_sources(content: str) -> dict[str, object]:
    if not content.strip() or len(content) > 100_000:
        return failure("invalid_content", "Provide 1–100,000 characters of source text.")
    import re
    try:
        sources = json.loads(content)
    except ValueError:
        sources = None
    if isinstance(sources, list) and all(isinstance(s, dict) for s in sources):
        findings = []
        for source in sources[:50]:
            text = source.get("text") or source.get("snippet") or source.get("description") or ""
            sentences = re.split(r"(?<=[.!?])\s+", str(text).strip())
            if text:
                findings.append({"url": source.get("url"), "finding": " ".join(sentences[:3])[:2000]})
        return success(findings=findings, method="extractive")
    sentences = re.split(r"(?<=[.!?])\s+", content.strip())
    return success(summary=" ".join(sentences[:3]), method="extractive_first_three_sentences")


if __name__ == "__main__":
    mcp.run(transport="stdio")
