"""Compare keyword vs hybrid ranking in-process on the fixed RAG-lite cohorts.

Uses a READ ONLY database transaction, the configured storage, allowlist and
existing index. Nothing is written except the new comparison CSV. Each case is
retrieved once per variant: keyword only, hybrid with local character n-grams
and, with ``--model``, hybrid with a local Ollama embedding model. The evidence
set must be identical across variants and only its order may differ. Embedding
calls go to Ollama on loopback only; vectors are never persisted.
"""

import argparse
import csv
import json
from pathlib import Path

from app.core.config import settings
from app.db.session import read_only_session
from app.schemas.rag_lite import RagQuery
from app.services.rag_lite.retriever import retrieve
from app.services.storage_service import get_storage

ROOT = Path(__file__).resolve().parents[3]
COHORTS = [
    ROOT / "research/ai-poc/rag_lite_eval_cases.csv",
    ROOT / "research/ai-poc/rag_lite_main_dam_cases.csv",
    ROOT / "research/ai-poc/rag_lite_multi_asset_cases.csv",
]


def expected_rank(row, citations):
    for rank, c in enumerate(citations, 1):
        if (
            (
                not row["expected_record_id"]
                or str(c.record_id) == row["expected_record_id"]
            )
            and (
                not row["expected_document_id"]
                or str(c.document_id) == row["expected_document_id"]
            )
            and (not row["expected_page"] or str(c.page) == row["expected_page"])
        ):
            return rank
    return None


def run(db, storage, row, variant):
    settings.rag_hybrid_enabled = variant != "keyword"
    if variant == "ngram":
        settings.rag_hybrid_backend = "ngram"
    elif variant != "keyword":
        settings.rag_hybrid_backend = "ollama"
        settings.rag_embedding_model = variant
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
    return retrieve(db, storage, settings, RagQuery(**body))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--model",
        help="Also compare a local Ollama embedding model, e.g. bge-m3",
    )
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output exists; choose a new path")
    variants = ["keyword", "ngram"] + ([args.model] if args.model else [])
    labels = {"keyword": "keyword", "ngram": "ngram", args.model: "model"}
    if args.model:
        from app.services.rag_lite.hybrid import OllamaEmbedder

        # Fail loudly here: inside retrieval a model failure silently keeps the
        # keyword order, which would make the comparison meaningless.
        OllamaEmbedder(args.model, 30).similarity("probe", ["probe"])
        settings.rag_embedding_timeout_seconds = 30
    storage = get_storage()
    rows, results = [], []
    for path in COHORTS:
        rows += [(path.stem, row) for row in csv.DictReader(path.open())]
    with read_only_session() as db:
        for cohort, row in rows:
            out = {v: run(db, storage, row, v) for v in variants}
            base = out["keyword"]
            expected = bool(row["expected_record_id"] or row["expected_document_id"])
            result = {
                "cohort": cohort,
                "case_id": row["case_id"],
                "candidates": base.pagination.total_results
                if base.pagination
                else len(base.citations),
            }
            for variant in variants:
                other = out[variant]
                label = labels[variant]
                if variant != "keyword":
                    result[f"{label}_same_evidence_set"] = {
                        c.citation_id for c in base.citations
                    } == {c.citation_id for c in other.citations} and (
                        base.pagination and base.pagination.total_results
                    ) == (other.pagination and other.pagination.total_results)
                    result[f"{label}_same_status_reasons"] = (
                        base.status,
                        base.reason_codes,
                    ) == (other.status, other.reason_codes)
                rank = expected_rank(row, other.citations) if expected else None
                result[f"{label}_rank"] = rank or ""
            results.append(result)
    settings.rag_hybrid_enabled = False
    settings.rag_hybrid_backend = "ngram"
    with args.output.open("x", newline="") as stream:
        writer = csv.DictWriter(
            stream, fieldnames=list(results[0]), lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(results)

    def metrics(key):
        scored = [r[key] for r in results if r["keyword_rank"] != ""]
        return {
            "hit@1": sum(rank == 1 for rank in scored),
            "hit@3": sum(rank != "" and rank <= 3 for rank in scored),
            "mrr": round(
                sum(1 / rank for rank in scored if rank) / max(len(scored), 1), 4
            ),
            "cases": len(scored),
        }

    hybrids = [labels[v] for v in variants if v != "keyword"]
    summary = {
        "cases": len(results),
        "keyword": metrics("keyword_rank"),
    }
    for label in hybrids:
        summary[label] = {
            **metrics(f"{label}_rank"),
            "evidence_set_unchanged": sum(
                r[f"{label}_same_evidence_set"] for r in results
            ),
            "status_and_reasons_unchanged": sum(
                r[f"{label}_same_status_reasons"] for r in results
            ),
            "changed_rank": [
                (r["case_id"], r["keyword_rank"], r[f"{label}_rank"])
                for r in results
                if r["keyword_rank"] != r[f"{label}_rank"]
            ],
        }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    unchanged = all(
        summary[label]["evidence_set_unchanged"] == len(results) for label in hybrids
    )
    return 0 if unchanged else 1


if __name__ == "__main__":
    raise SystemExit(main())
