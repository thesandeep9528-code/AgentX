"""Assess observable source properties without treating reputation as proof."""

from datetime import datetime, timezone
from urllib.parse import urlsplit

from .research_deduplicator import similarity, canonical_url


def assess_source(source, question="", claim="", corroborating_groups=()):
    url = canonical_url(source.get("canonical_url") or source.get("url", ""))
    host = urlsplit(url).hostname if url else None
    date = source.get("published_at")
    age_days = None
    if date:
        try:
            parsed = datetime.fromisoformat(str(date).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            age_days = (datetime.now(timezone.utc) - parsed).days
        except ValueError:
            pass
    text = source.get("text") or ""
    return {"url": url, "domain": host, "identity": source.get("title") or None,
            "author": source.get("author") or None, "published_at": date, "age_days": age_days,
            "possibly_outdated": age_days > 730 if age_days is not None else None,
            "domain_reputation": "unverified", "relevance": similarity(question, text or source.get("snippet", "")),
            "direct_claim_match": bool(claim and claim.casefold() in text.casefold()),
            "distinct_content_groups": len(set(corroborating_groups)),
            "independent_corroboration": "unverified",
            "extracted": bool(text), "limitations": ["Domain identity and age alone do not establish accuracy."]}
