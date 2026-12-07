"""Semantic fallback for paraphrased questions ("level B"), measurement only.

Keyword retrieval requires every meaningful keyword, so paraphrases
("how long is the dam crest" vs a field labelled "chiều dài đỉnh đập") and
cross-language questions miss reviewed evidence that is there. This module
scores the *same admissible pool* the keyword retriever would search (scope,
authorization, checksum, index, section scope, excluded instructional
passages, optional OCR) against the question with an embedding similarity.

Gates kept from keyword retrieval:

- out-of-scope or rule-bypass questions and scope mismatches return nothing;
- every numeric literal in the question must appear in the candidate;
- a similarity threshold, separate for reviewed fields and PDF passages.

It is not wired into ``retrieve``: Stage 32 only measures whether a fallback
used when keyword search finds nothing would recover paraphrases without
admitting evidence for questions that have none.
"""

from dataclasses import dataclass

from sqlalchemy import select

from app.models.asset import Asset
from app.services.rag_lite import ocr
from app.services.rag_lite.indexer import inspect_document, load_allowlist
from app.services.rag_lite.retriever import (
    UNSUPPORTED,
    documents_for_reservoir,
    fold,
    reviewed_records,
)
from app.services.rag_lite.sections import scoped_chunks
from app.services.rag_lite.vocabulary import numeric_literals, scoped_question


@dataclass(frozen=True)
class Pool:
    question: str
    records: list
    chunks: list  # (doc, chunk)
    refused: str | None = None


def record_text(record) -> str:
    return f"{record.attribute_label}. {record.attribute_key.replace('_', ' ')}"


def record_values(record) -> str:
    return " ".join(
        str(v)
        for v in (
            record.attribute_label,
            record.value_number,
            record.value_text,
            record.unit,
        )
        if v is not None
    )


def admissible_pool(db, storage, settings, request) -> Pool:
    """Everything keyword retrieval could return for ``request``, unranked."""
    if any(phrase in fold(request.question) for phrase in UNSUPPORTED):
        return Pool(request.question, [], [], "OUT_OF_SCOPE")
    question, records = request.question, []
    if request.asset_id:
        asset = db.get(Asset, request.asset_id)
        if asset is None or asset.reservoir_id != request.reservoir_id:
            return Pool(question, [], [], "SCOPE_MISMATCH")
        assets = list(
            db.scalars(select(Asset).where(Asset.reservoir_id == request.reservoir_id))
        )
        question, mismatch = scoped_question(request.question, asset, assets)
        if mismatch:
            return Pool(question, [], [], "SCOPE_MISMATCH")
        records = [
            r
            for r in reviewed_records(db, asset.id)
            if r.source.reservoir_id == request.reservoir_id
        ]
    source_ids = {r.source_id for r in records}
    documents = [
        doc
        for doc in documents_for_reservoir(db, request.reservoir_id)
        if not request.asset_id or doc.source_id in source_ids
    ]
    allowlist = load_allowlist(settings.rag_lite_allowlist_path)
    chunks = []
    for doc in documents:
        index, issues = inspect_document(storage, settings, doc, allowlist)
        extra, _, _ = ocr.apply(settings, doc, index, issues)
        if not index:
            continue
        for chunk in scoped_chunks(index, request.asset_id) + extra:
            if any(phrase in fold(chunk["text"]) for phrase in UNSUPPORTED[15:]):
                continue
            chunks.append((doc, chunk))
    # Reviewed fields need a selected asset; query types narrow the pool.
    if request.query_type == "document":
        records = []
    if request.query_type == "attribute":
        chunks = []
    return Pool(question, records, chunks)


@dataclass(frozen=True)
class Scored:
    kind: str  # "record" | "chunk"
    score: float
    item: object  # record, or (doc, chunk)


def score_pool(pool: Pool, similarity) -> tuple[list[Scored], list[Scored]]:
    """Gate by numeric literals, then score; each list sorted best first."""
    numbers = numeric_literals(pool.question)
    records = [r for r in pool.records if numbers <= numeric_literals(record_values(r))]
    chunks = [
        (doc, chunk)
        for doc, chunk in pool.chunks
        if numbers <= numeric_literals(chunk["text"])
    ]
    record_scores = (
        similarity(pool.question, [record_text(r) for r in records]) if records else []
    )
    chunk_scores = (
        similarity(pool.question, [chunk["text"] for _, chunk in chunks])
        if chunks
        else []
    )

    def ordered(kind, items, scores):
        rows = [
            Scored(kind, float(s), item) for item, s in zip(items, scores, strict=True)
        ]
        return sorted(rows, key=lambda row: -row.score)

    return (
        ordered("record", records, record_scores),
        ordered("chunk", chunks, chunk_scores),
    )


def fallback(
    records: list[Scored],
    chunks: list[Scored],
    record_threshold: float,
    chunk_threshold: float,
    top_k: int = 3,
) -> list[Scored]:
    """Reviewed fields first (as in keyword retrieval), then passages."""
    kept = [r for r in records if r.score >= record_threshold] + [
        c for c in chunks if c.score >= chunk_threshold
    ]
    return kept[:top_k]
