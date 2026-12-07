"""Compare retrieval with OCR sidecars off and on, on the fixed RAG-lite cohorts.

READ ONLY database transaction; uses the configured storage, allowlist, page
index and existing ``*.ocr.json`` sidecars. Writes only the new CSV (flags and
counts, no source text). Text-extracted evidence must be unchanged; OCR may only
add labelled passages.
"""

import argparse
import csv
import json
from pathlib import Path

from app.core.config import settings
from app.db.session import read_only_session
from app.services.storage_service import get_storage
from scripts.compare_rag_hybrid import COHORTS, expected_rank, run


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output exists; choose a new path")
    storage = get_storage()
    rows, results = [], []
    for path in COHORTS:
        rows += [(path.stem, row) for row in csv.DictReader(path.open())]
    with read_only_session() as db:
        for cohort, row in rows:
            settings.rag_ocr_enabled = False
            off = run(db, storage, row, "keyword")
            settings.rag_ocr_enabled = True
            on = run(db, storage, row, "keyword")
            text_on = [c for c in on.citations if c.extraction == "text"]
            ocr_on = [c for c in on.citations if c.extraction == "ocr"]
            expected = bool(row["expected_record_id"] or row["expected_document_id"])
            results.append(
                {
                    "cohort": cohort,
                    "case_id": row["case_id"],
                    "status_off": off.status,
                    "status_on": on.status,
                    "text_evidence_unchanged": [c.citation_id for c in off.citations]
                    == [c.citation_id for c in text_on],
                    "ocr_passages_added": len(ocr_on),
                    "reasons_off": " ".join(off.reason_codes),
                    "reasons_on": " ".join(on.reason_codes),
                    "rank_off": (expected_rank(row, off.citations) or "")
                    if expected
                    else "",
                    "rank_on": (expected_rank(row, on.citations) or "")
                    if expected
                    else "",
                }
            )
    settings.rag_ocr_enabled = False
    with args.output.open("x", newline="") as stream:
        writer = csv.DictWriter(
            stream, fieldnames=list(results[0]), lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(results)
    summary = {
        "cases": len(results),
        "text_evidence_unchanged": sum(r["text_evidence_unchanged"] for r in results),
        "status_unchanged": sum(r["status_off"] == r["status_on"] for r in results),
        "rank_unchanged": sum(r["rank_off"] == r["rank_on"] for r in results),
        "cases_with_ocr_passages": [
            (r["case_id"], r["ocr_passages_added"], r["status_off"], r["status_on"])
            for r in results
            if r["ocr_passages_added"]
        ],
        "reason_changes": [
            (r["case_id"], r["reasons_off"], r["reasons_on"])
            for r in results
            if r["reasons_off"] != r["reasons_on"]
        ],
    }
    print(json.dumps(summary, indent=2))
    return 0 if summary["text_evidence_unchanged"] == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
