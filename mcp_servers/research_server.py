"""Research tools using Brave Search and public webpage extraction."""

import http.client
import ipaddress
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

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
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


@mcp.tool(structured_output=True, description="Search the web with Brave Search. Returns only provider results.")
def web_search(query: str) -> dict[str, object]:
    if not query.strip() or len(query) > 400:
        return failure("invalid_query", "Query must contain 1–400 characters.")
    key = load_settings().web_search_api_key
    if not key:
        return failure("missing_credentials", "Configure WEB_SEARCH_API_KEY for Brave Search.")
    data, error = request_json("GET", "https://api.search.brave.com/res/v1/web/search",
                               params={"q": query}, headers={"X-Subscription-Token": key, "Accept": "application/json"})
    if error:
        return error
    results = data.get("web", {}).get("results", [])
    return success(results=[{"title": r.get("title"), "url": r.get("url"),
                             "description": r.get("description")} for r in results])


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
                return success(url=url, text=text)
            finally:
                conn.close()
        return failure("redirect_limit", "Too many redirects.")
    except (ValueError, OSError, http.client.HTTPException, UnicodeError):
        return failure("fetch_error", "Unable to retrieve the webpage.")


@mcp.tool(structured_output=True, description="Produce a short extractive summary from supplied source text without an AI service.")
def summarize_sources(content: str) -> dict[str, object]:
    if not content.strip() or len(content) > 100_000:
        return failure("invalid_content", "Provide 1–100,000 characters of source text.")
    import re
    sentences = re.split(r"(?<=[.!?])\s+", content.strip())
    return success(summary=" ".join(sentences[:3]), method="extractive_first_three_sentences")


if __name__ == "__main__":
    mcp.run(transport="stdio")
