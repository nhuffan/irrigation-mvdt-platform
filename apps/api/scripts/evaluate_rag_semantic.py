"""Measure a semantic fallback ("level B") against keyword retrieval.

READ ONLY database transaction over the configured storage, allowlist and page
index. For every case of the paraphrase cohort and the three fixed cohorts:

1. keyword retrieval as deployed (hit = expected evidence in the top 3);
2. the admissible pool for the same request, scored with a local Ollama
   embedding model after the numeric-literal gate (``semantic.py``);
3. a fallback used only when keyword retrieval returns nothing and the request
   was not refused, keeping candidates above a threshold.

Thresholds are calibrated on the negatives (cases that must return nothing):
just above the best-scoring negative candidate, separately for reviewed fields
and PDF passages. A leave-one-out check recalibrates without each negative to
estimate how often an unseen negative would leak. Output: a CSV of scores,
ranks and flags (no source text) and a JSON summary.
"""

import argparse
import csv
import json
from pathlib import Path

from app.core.config import settings
from app.db.session import read_only_session
from app.schemas.rag_lite import RagQuery
from app.services.rag_lite import semantic
from app.services.rag_lite.hybrid import OllamaEmbedder
from app.services.rag_lite.retriever import retrieve
from app.services.storage_service import get_storage

ROOT = Path(__file__).resolve().parents[3]
COHORTS = [
    ROOT / "research/ai-poc/rag_lite_paraphrase_cases.csv",
    ROOT / "research/ai-poc/rag_lite_eval_cases.csv",
    ROOT / "research/ai-poc/rag_lite_main_dam_cases.csv",
    ROOT / "research/ai-poc/rag_lite_multi_asset_cases.csv",
]
MARGIN = 0.01
TOP_K = 3


def request_for(row) -> RagQuery:
    body = {
        "question": row["question"],
        "reservoir_id": row["reservoir_id"],
        "asset_id": row["asset_id"] or None,
        "all_authorized_docs": row["all_authorized_docs"] == "true",
        "query_type": row["query_type"],
        "page": 1,
        "page_size": 20,
    }
    if row["attribute_key"]:
        body["attribute_key"] = row["attribute_key"]
    return RagQuery(**body)


def pages(row) -> set[str]:
    allowed = row.get("allowed_pages") or row["expected_page"]
    return {p for p in allowed.split("|") if p}


def is_expected(row, record_id=None, document_id=None, page=None) -> bool:
    if row["expected_record_id"]:
        return str(record_id) == row["expected_record_id"]
    if row["expected_document_id"]:
        return str(document_id) == row["expected_document_id"] and str(page) in pages(
            row
        )
    return False


def scored_is_expected(row, scored) -> bool:
    if scored.kind == "record":
        return is_expected(row, record_id=scored.item.id)
    doc, chunk = scored.item
    return is_expected(row, document_id=doc.id, page=chunk["page"])


def rank_of(row, items) -> int | None:
    for rank, item in enumerate(items, 1):
        if scored_is_expected(row, item):
            return rank
    return None


def thresholds(negatives, exclude=None):
    def best(key):
        values = [n[key] for n in negatives if n is not exclude and n[key] is not None]
        return round(max(values) + MARGIN, 4) if values else 0.0

    return best("best_record_score"), best("best_chunk_score")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default="bge-m3")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output exists; choose a new path")
    embedder = OllamaEmbedder(args.model, 120)
    embedder.similarity("probe", ["probe"])  # fail loudly before measuring
    storage = get_storage()
    rows = []
    for path in COHORTS:
        rows += [(path.stem, row) for row in csv.DictReader(path.open())]
    cases, pool_violations = [], []
    with read_only_session() as db:
        for cohort, row in rows:
            request = request_for(row)
            keyword = retrieve(db, storage, settings, request)
            pool = semantic.admissible_pool(db, storage, settings, request)
            # The pool must contain everything keyword retrieval returned.
            pool_keys = {str(r.id) for r in pool.records} | {
                (str(doc.id), chunk["chunk_id"]) for doc, chunk in pool.chunks
            }
            for c in keyword.citations:
                key = (
                    str(c.record_id)
                    if c.kind == "technical_attribute"
                    else (str(c.document_id), c.citation_id.removeprefix("doc-"))
                )
                if key not in pool_keys:
                    pool_violations.append(row["case_id"])
            records, chunks = (
                semantic.score_pool(pool, embedder.similarity)
                if not pool.refused
                else ([], [])
            )
            positive = bool(row["expected_record_id"] or row["expected_document_id"])
            keyword_rank = next(
                (
                    rank
                    for rank, c in enumerate(keyword.citations[:TOP_K], 1)
                    if is_expected(row, c.record_id, c.document_id, c.page)
                ),
                None,
            )
            cases.append(
                {
                    "cohort": cohort,
                    "case_id": row["case_id"],
                    "variant": row.get("variant", ""),
                    "positive": positive,
                    "refused": pool.refused or "",
                    "keyword_citations": len(keyword.citations),
                    "keyword_hit": keyword_rank is not None,
                    "pool_records": len(pool.records),
                    "pool_chunks": len(pool.chunks),
                    "best_record_score": round(records[0].score, 4)
                    if records
                    else None,
                    "best_chunk_score": round(chunks[0].score, 4) if chunks else None,
                    "second_record_score": round(records[1].score, 4)
                    if len(records) > 1
                    else None,
                    "second_chunk_score": round(chunks[1].score, 4)
                    if len(chunks) > 1
                    else None,
                    "expected_record_rank": rank_of(row, records) if positive else None,
                    "expected_chunk_rank": rank_of(row, chunks) if positive else None,
                    "_scored": (records, chunks),
                    "_row": row,
                }
            )
    # Negatives: must return nothing; only those keyword search keeps empty
    # and that are not refused reach the fallback.
    negatives = [
        c
        for c in cases
        if not c["positive"] and not c["keyword_citations"] and not c["refused"]
    ]
    record_t, chunk_t = thresholds(negatives)

    def outcome(case, rt, ct):
        if case["keyword_citations"] or case["refused"]:
            return None
        records, chunks = case["_scored"]
        return semantic.fallback(records, chunks, rt, ct, TOP_K)

    for case in cases:
        kept = outcome(case, record_t, chunk_t)
        case["fallback_used"] = kept is not None
        case["fallback_results"] = len(kept) if kept else 0
        case["fallback_hit"] = bool(
            kept and any(scored_is_expected(case["_row"], s) for s in kept)
        )
        case["final_hit"] = case["keyword_hit"] or case["fallback_hit"]

    # Policy 2: only the top reviewed field, and only if it clearly beats the
    # runner-up (near misses sit among several similar fields).
    def gap(case):
        records, _ = case["_scored"]
        if not records:
            return None
        return records[0].score - (records[1].score if len(records) > 1 else 0.0)

    def gap_threshold(exclude=None):
        values = [gap(n) for n in negatives if n is not exclude and gap(n) is not None]
        return round(max(values) + MARGIN, 4) if values else 0.0

    def gap_outcome(case, threshold):
        if case["keyword_citations"] or case["refused"] or gap(case) is None:
            return []
        records, _ = case["_scored"]
        return records[:1] if gap(case) >= threshold else []

    gap_t = gap_threshold()
    gap_loo = [n["case_id"] for n in negatives if gap_outcome(n, gap_threshold(n))]

    # Policy 3: suggestions only. The top candidates are offered as "did you
    # mean" shortcuts that the user must pick; nothing is admitted as evidence.
    def suggested(case, kind_index):
        if case["keyword_citations"] or case["refused"]:
            return None
        rank = rank_of(case["_row"], case["_scored"][kind_index])
        return rank

    loo_leaks = []
    for negative in negatives:
        rt, ct = thresholds(negatives, exclude=negative)
        if outcome(negative, rt, ct):
            loo_leaks.append(negative["case_id"])
    sweep = []
    for step in range(8):
        value = round(0.40 + step * 0.05, 2)
        sweep.append(
            {
                "threshold": value,
                "positives_rescued": sum(
                    c["positive"]
                    and not c["keyword_hit"]
                    and bool(
                        (kept := outcome(c, value, value))
                        and any(scored_is_expected(c["_row"], s) for s in kept)
                    )
                    for c in cases
                ),
                "negatives_leaked": sum(
                    bool(outcome(c, value, value)) for c in negatives
                ),
            }
        )
    with args.output.open("x", newline="") as stream:
        fields = [k for k in cases[0] if not k.startswith("_")]
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows({k: c[k] for k in fields} for c in cases)

    def cohort_summary(selected):
        positives = [c for c in selected if c["positive"]]
        return {
            "cases": len(selected),
            "positives": len(positives),
            "keyword_hits": sum(c["keyword_hit"] for c in positives),
            "level_b_hits": sum(c["final_hit"] for c in positives),
            "rescued": [
                c["case_id"]
                for c in positives
                if c["fallback_hit"] and not c["keyword_hit"]
            ],
            "still_missed": [c["case_id"] for c in positives if not c["final_hit"]],
            "negatives": len(selected) - len(positives),
            "negatives_with_fallback_evidence": [
                c["case_id"]
                for c in selected
                if not c["positive"] and c["fallback_results"]
            ],
            "positives_with_wrong_fallback_evidence": [
                c["case_id"]
                for c in positives
                if c["fallback_results"] and not c["fallback_hit"]
            ],
        }

    misses = [c for c in cases if c["positive"] and not c["keyword_hit"]]
    record_misses = [c for c in misses if c["_row"]["expected_record_id"]]
    page_misses = [c for c in misses if c["_row"]["expected_document_id"]]

    def within(selected, kind_index, k):
        return sum(
            (rank := suggested(c, kind_index)) is not None and rank <= k
            for c in selected
        )

    summary = {
        "model": args.model,
        "keyword_misses": {"fields": len(record_misses), "pages": len(page_misses)},
        "policy_threshold_top3": {
            "rescued": sum(c["fallback_hit"] for c in misses),
            "wrong_evidence": sorted(
                c["case_id"]
                for c in misses
                if c["fallback_results"] and not c["fallback_hit"]
            ),
            "negatives_leaked": sum(bool(c["fallback_results"]) for c in negatives),
            "leave_one_out_leaks": loo_leaks,
        },
        "policy_top1_gap": {
            "gap_threshold": gap_t,
            "rescued": sum(
                any(scored_is_expected(c["_row"], s) for s in gap_outcome(c, gap_t))
                for c in misses
            ),
            "wrong_evidence": sorted(
                c["case_id"]
                for c in misses
                if (kept := gap_outcome(c, gap_t))
                and not scored_is_expected(c["_row"], kept[0])
            ),
            "negatives_leaked": sum(bool(gap_outcome(c, gap_t)) for c in negatives),
            "leave_one_out_leaks": gap_loo,
        },
        "policy_suggestions": {
            "fields_top1": within(record_misses, 0, 1),
            "fields_top3": within(record_misses, 0, 3),
            "pages_top1": within(page_misses, 1, 1),
            "pages_top3": within(page_misses, 1, 3),
            "evidence_admitted": 0,
        },
        "thresholds": {"record": record_t, "chunk": chunk_t, "margin": MARGIN},
        "calibration_negatives": len(negatives),
        "leave_one_out_leaks": loo_leaks,
        "pool_violations": sorted(set(pool_violations)),
        "paraphrase": cohort_summary(
            [c for c in cases if c["cohort"] == COHORTS[0].stem]
        ),
        "fixed_cohorts": cohort_summary(
            [c for c in cases if c["cohort"] != COHORTS[0].stem]
        ),
        "by_variant": {
            variant: {
                "positives": sum(1 for c in cases if c["variant"] == variant),
                "keyword_hits": sum(
                    c["keyword_hit"] for c in cases if c["variant"] == variant
                ),
                "level_b_hits": sum(
                    c["final_hit"] for c in cases if c["variant"] == variant
                ),
            }
            for variant in ("synonym", "cross_language", "unaccented")
        },
        "single_threshold_sweep": sweep,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if not pool_violations else 1


if __name__ == "__main__":
    raise SystemExit(main())
