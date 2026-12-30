"""Store bounded extracted text outside SQLite, addressed by content hash."""

import hashlib
from pathlib import Path

from monitoring.event_manager import redact

ROOT = Path(__file__).resolve().parents[1] / "database" / "research_sources"


def archive_text(text):
    clean = redact(str(text)[:100_000], bounded=False)
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()
    try:
        if ROOT.is_symlink():
            raise OSError("Unsafe archive directory.")
        ROOT.mkdir(parents=True, exist_ok=True)
        path = ROOT / (digest + ".txt")
        try:
            with path.open("x", encoding="utf-8") as file:
                file.write(clean)
        except FileExistsError:
            pass
        return digest
    except OSError:
        return None


def compact_output(value):
    if isinstance(value, dict) and isinstance(value.get("text"), str) and "canonical_url" in value:
        text = value["text"]
        return {**value, "text": text[:2000], "text_excerpt": True,
                "content_ref": archive_text(text), "text_length": len(text)}
    if isinstance(value, dict) and isinstance(value.get("metadata"), dict) and value["metadata"].get("document_id"):
        compact = dict(value)
        for key in ("chunks", "matches"):
            if isinstance(compact.get(key), list):
                items = []
                for item in compact[key]:
                    if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                        items.append(item)
                        continue
                    text = item["text"]
                    items.append({**item, "text": text[:1000], "text_excerpt": True,
                                  "content_ref": archive_text(text), "text_length": len(text)})
                compact[key] = items
        return compact
    return value


def compact_steps(steps):
    return {sid: {**step, "output_result": compact_output(step.get("output_result"))}
            for sid, step in steps.items()}


def compact_history(history):
    return [{**item, "steps": compact_steps(item["steps"])} for item in history]
