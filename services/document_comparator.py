"""Compare document sections while preserving their original locations."""

from difflib import SequenceMatcher


def compare_documents(documents):
    if len(documents) < 2:
        raise ValueError("Provide at least two extracted documents.")
    comparisons = []
    primary = documents[0]
    for other in documents[1:]:
        left = [c for c in primary["chunks"] if c["text"].strip()]
        right = [c for c in other["chunks"] if c["text"].strip()]
        matcher = SequenceMatcher(None, [c["text"] for c in left], [c["text"] for c in right], autojunk=False)
        changes = []
        for opcode, i1, i2, j1, j2 in matcher.get_opcodes():
            if opcode != "equal":
                changes.append({"change_type": {"replace": "changed", "delete": "removed",
                                                "insert": "added"}[opcode],
                    "left": [{"location": c["location"], "text": c["text"]} for c in left[i1:i2]],
                    "right": [{"location": c["location"], "text": c["text"]} for c in right[j1:j2]]})
        comparisons.append({"left_document": primary["metadata"]["document_id"],
                            "right_document": other["metadata"]["document_id"],
                            "changes": changes,
                            "left_tables": primary["tables"], "right_tables": other["tables"]})
    return {"comparisons": comparisons, "method": "section_sequence_diff",
            "limitations": ["Differences reflect extracted text and table order. Formatting and meaning may be missed."]}
