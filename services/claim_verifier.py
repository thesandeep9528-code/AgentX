"""Evidence-bound claim extraction and conservative textual verification."""

import re

from .research_deduplicator import deduplicate_claims, similarity, tokens

NEGATION = {"not", "never", "no", "cannot", "without"}


def sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|[\r\n]+", str(text)) if s.strip()]


def extract_claims(sources, limit=30):
    candidates = []
    for source in sources:
        for sentence in sentences(source.get("text") or ""):
            if 5 <= len(tokens(sentence)) <= 80 and not sentence.endswith("?"):
                candidates.append(sentence)
    return deduplicate_claims(candidates)[:limit]


def verify_claim(claim, sources):
    supporting, contradicting, partial = [], [], []
    target = tokens(claim)
    for source in sources:
        # Cite the fetched page, even when it advertises a different canonical URL.
        url = source.get("url")
        if not url or not source.get("text"):
            continue
        for sentence in sentences(source["text"]):
            words = tokens(sentence)
            ref = {"url": url, "quote": sentence[:2000], "content_group": source.get("content_group") or url}
            if target == words:
                supporting.append(ref)
                break
            a, b = set(target), set(words)
            if similarity(claim, sentence) >= .75:
                if bool(a & NEGATION) != bool(b & NEGATION) and a - NEGATION == b - NEGATION:
                    contradicting.append(ref)
                elif re.findall(r"\b\d+(?:\.\d+)?\b", claim) != re.findall(r"\b\d+(?:\.\d+)?\b", sentence) and (
                    [w for w in target if not w.isdigit()] == [w for w in words if not w.isdigit()]
                ):
                    contradicting.append(ref)
                else:
                    partial.append(ref)
    status = ("Contradicted" if contradicting else "Supported" if supporting else
              "Partially supported" if partial else "Not verified")
    return {"claim": claim, "status": status, "supporting": supporting,
            "contradicting": contradicting, "partial": partial,
            "distinct_content_groups": len({r["content_group"] for r in supporting}),
            "independence_verified": False}
