"""Measure "did you mean" suggestions end to end (Stage 33).

READ ONLY database transaction over the configured storage, allowlist and page
index. For every case of the paraphrase cohort and the three fixed cohorts:

1. keyword retrieval as the web sends it (page 1, five results);
2. the suggestions the API would return with ``RAG_SUGGESTIONS_ENABLED`` and a
   local Ollama embedding model (``semantic.did_you_mean``);
3. every suggestion is "picked": the exact follow-up search (``attribute_key``
   or ``passage_id``) must return exactly the suggested field or passage, and
   is checked against the case's expected evidence.

Suggestions are never evidence, so negatives may receive suggestions; what
matters is that nothing is admitted without a pick, that keyword hits are
unchanged and that picking returns only what was offered. Output: a CSV of
ranks, counts and timings (no source text) and a JSON summary.
"""

import argparse
import csv
import json
from pathlib import Path
from time import perf_counter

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


def base_request(row) -> dict:
    body = {
        "question": row["question"],
        "reservoir_id": row["reservoir_id"],
        "asset_id": row["asset_id"] or None,
        "all_authorized_docs": row["all_authorized_docs"] == "true",
        "query_type": row["query_type"],
        "page": 1,
        "page_size": 5,
    }
    if row["attribute_key"]:
        body["attribute_key"] = row["attribute_key"]
    return body


def pick_request(row, suggestion) -> RagQuery:
    body = base_request(row) | {"question": suggestion.question}
    body.pop("attribute_key", None)
    if suggestion.kind == "field":
        body |= {"query_type": "attribute", "attribute_key": suggestion.attribute_key}
    else:
        body |= {"query_type": "document", "passage_id": suggestion.passage_id}
    return RagQuery(**body)


def pages(row) -> set[str]:
    allowed = row.get("allowed_pages") or row["expected_page"]
    return {p for p in allowed.split("|") if p}


def is_expected(row, citation) -> bool:
    if row["expected_record_id"]:
        return str(citation.record_id) == row["expected_record_id"]
    if row["expected_document_id"]:
        return str(citation.document_id) == row["expected_document_id"] and str(
            citation.page
        ) in pages(row)
    return False


def exact_pick(suggestion, result) -> bool:
    if len(result.citations) != 1:
        return False
    citation = result.citations[0]
    if suggestion.kind == "field":
        return citation.attribute_key == suggestion.attribute_key
    return (
        citation.citation_id == suggestion.passage_id
        and citation.page == suggestion.page
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default="bge-m3")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output exists; choose a new path")
    embedder = OllamaEmbedder(args.model, 120)
    embedder.similarity("probe", ["probe"])  # fail loudly before measuring
    enabled = settings.model_copy(update={"rag_suggestions_enabled": True})
    storage = get_storage()
    rows = []
    for path in COHORTS:
        rows += [(path.stem, row) for row in csv.DictReader(path.open())]
    cases, violations = [], []
    with read_only_session() as db:
        for cohort, row in rows:
            request = RagQuery(**base_request(row))
            keyword = retrieve(db, storage, settings, request)
            same = retrieve(db, storage, enabled, request)
            if [c.citation_id for c in same.citations] != [
                c.citation_id for c in keyword.citations
            ]:
                violations.append(f"{row['case_id']}: keyword result changed")
            started = perf_counter()
            offered = (
                semantic.did_you_mean(
                    db, storage, enabled, request, keyword, embedder.similarity
                )
                or []
            )
            latency = round((perf_counter() - started) * 1000)
            if keyword.citations and offered:
                violations.append(f"{row['case_id']}: suggestions beside a hit")
            field_rank = passage_rank = None
            for kind in ("field", "passage"):
                for rank, suggestion in enumerate(
                    (s for s in offered if s.kind == kind), 1
                ):
                    picked = retrieve(
                        db, storage, settings, pick_request(row, suggestion)
                    )
                    if not exact_pick(suggestion, picked):
                        violations.append(
                            f"{row['case_id']}: pick {kind} {rank} not exact"
                        )
                        continue
                    if is_expected(row, picked.citations[0]):
                        if kind == "field" and field_rank is None:
                            field_rank = rank
                        if kind == "passage" and passage_rank is None:
                            passage_rank = rank
            positive = bool(row["expected_record_id"] or row["expected_document_id"])
            keyword_hit = any(is_expected(row, c) for c in keyword.citations[:3])
            cases.append(
                {
                    "cohort": cohort,
                    "case_id": row["case_id"],
                    "variant": row.get("variant", ""),
                    "positive": positive,
                    "expects": "field"
                    if row["expected_record_id"]
                    else "page"
                    if row["expected_document_id"]
                    else "",
                    "keyword_citations": len(keyword.citations),
                    "keyword_hit": keyword_hit,
                    "suggested_fields": sum(s.kind == "field" for s in offered),
                    "suggested_passages": sum(s.kind == "passage" for s in offered),
                    "expected_field_rank": field_rank,
                    "expected_passage_rank": passage_rank,
                    "suggestion_ms": latency,
                }
            )
    with args.output.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(cases[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(cases)

    misses = [c for c in cases if c["positive"] and not c["keyword_hit"]]
    field_misses = [c for c in misses if c["expects"] == "field"]
    page_misses = [c for c in misses if c["expects"] == "page"]
    negatives = [c for c in cases if not c["positive"]]

    def within(selected, key, k):
        return sum(c[key] is not None and c[key] <= k for c in selected)

    def recovered(selected):
        return sum(
            c["expected_field_rank"] is not None
            or c["expected_passage_rank"] is not None
            for c in selected
        )

    timings = sorted(c["suggestion_ms"] for c in cases if not c["keyword_citations"])
    summary = {
        "model": args.model,
        "cases": len(cases),
        "keyword_misses": {"fields": len(field_misses), "pages": len(page_misses)},
        "recovered_by_a_pick": recovered(misses),
        "fields_top1": within(field_misses, "expected_field_rank", 1),
        "fields_top3": within(field_misses, "expected_field_rank", 3),
        "pages_top1": within(page_misses, "expected_passage_rank", 1),
        "pages_top3": within(page_misses, "expected_passage_rank", 3),
        "by_variant": {
            variant: {
                "misses": sum(c["variant"] == variant for c in misses),
                "recovered": recovered([c for c in misses if c["variant"] == variant]),
            }
            for variant in ("synonym", "cross_language", "unaccented")
        },
        "negatives": len(negatives),
        "negatives_with_suggestions": sum(
            bool(c["suggested_fields"] or c["suggested_passages"]) for c in negatives
        ),
        "evidence_admitted_without_pick": sum(
            c["keyword_citations"] for c in negatives
        ),
        "suggestions_beside_keyword_hits": sum(
            bool(c["keyword_citations"])
            and bool(c["suggested_fields"] or c["suggested_passages"])
            for c in cases
        ),
        "suggestion_latency_ms": {
            "median": timings[len(timings) // 2] if timings else None,
            "max": timings[-1] if timings else None,
        },
        "violations": violations,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if not violations else 1


if __name__ == "__main__":
    raise SystemExit(main())
