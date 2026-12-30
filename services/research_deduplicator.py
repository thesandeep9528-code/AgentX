"""Conservative URL, text and claim deduplication for collected sources."""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def canonical_url(url):
    try:
        p = urlsplit(url)
        if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
            return ""
        query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                 if not k.lower().startswith("utm_") and k.lower() not in {"gclid", "fbclid"}]
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/") or "/",
                           urlencode(sorted(query)), ""))
    except (ValueError, TypeError, AttributeError):
        return ""


def tokens(text):
    return re.findall(r"\b[\w]+\b", str(text).casefold())


def similarity(a, b):
    a, b = set(tokens(a)), set(tokens(b))
    return len(a & b) / len(a | b) if a and b else 0.0


def deduplicate_sources(sources):
    unique, duplicates, urls = [], [], {}
    for source in sources:
        url = canonical_url(source.get("canonical_url") or source.get("url", ""))
        if not url:
            continue
        if url in urls:
            duplicates.append({"url": source.get("url"), "of": urls[url], "reason": "same_url"})
            continue
        text = source.get("text") or source.get("snippet") or source.get("description") or ""
        match = next((s for s in unique if len(tokens(text)) >= 25 and
                      similarity(text, s.get("text") or s.get("snippet") or s.get("description") or "") >= .88), None)
        item = {**source, "canonical_url": url, "content_group": match["canonical_url"] if match else url}
        urls[url] = url
        unique.append(item)
        if match:
            duplicates.append({"url": url, "of": match["canonical_url"], "reason": "similar_content"})
    return unique, duplicates


def deduplicate_claims(claims):
    seen, result = set(), []
    for claim in claims:
        key = tuple(tokens(claim))
        if key and key not in seen:
            seen.add(key)
            result.append(claim)
    return result
