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

Stage 32 measured that a threshold cannot separate paraphrases from
questions without evidence, so nothing here is admitted as evidence. Stage 33
uses the ranking only for "did you mean" suggestions (``did_you_mean``) shown
when keyword search finds nothing; picking one runs an exact search by
``attribute_key`` or ``passage_id`` over the same admissible pool.
"""

from dataclasses import dataclass

from sqlalchemy import select

from app.models.asset import Asset
from app.schemas.rag_lite import SearchSuggestion
from app.services.rag_lite import hybrid, ocr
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


SUGGESTIONS_PER_KIND = 3
EXCERPT_CHARS = 160
NO_SUGGESTIONS = {"OUT_OF_SCOPE", "SCOPE_MISMATCH"}


def field_question(record) -> str:
    """The label without its provenance qualifier, as in suggested questions.

    Qualifiers such as "(không xác nhận hiện trạng)" would trip the
    out-of-scope guard when the pick is searched.
    """
    return record.attribute_label.partition(" theo ")[0].strip() or record.attribute_key


def suggest(pool: Pool, similarity, asked: str, top_k: int = SUGGESTIONS_PER_KIND):
    """Best-ranked reviewed fields, then best pages (one passage per page).

    ``asked`` is the user's own question, kept for a picked passage.
    """
    if pool.refused:
        return []
    records, chunks = score_pool(pool, similarity)
    result = [
        SearchSuggestion(
            kind="field",
            label=row.item.attribute_label,
            question=field_question(row.item),
            attribute_key=row.item.attribute_key,
        )
        for row in records[:top_k]
    ]
    pages = set()
    for row in chunks:
        doc, chunk = row.item
        if (doc.id, chunk["page"]) in pages:
            continue
        pages.add((doc.id, chunk["page"]))
        text = chunk["text"]
        result.append(
            SearchSuggestion(
                kind="passage",
                label=f"{doc.original_file_name} · p.{chunk['page']}",
                question=asked,
                passage_id=f"doc-{chunk['chunk_id']}",
                document_title=doc.original_file_name,
                page=chunk["page"],
                excerpt=text[:EXCERPT_CHARS]
                + ("…" if len(text) > EXCERPT_CHARS else ""),
                extraction=chunk.get("source", "text"),
            )
        )
        if len(pages) == top_k:
            break
    return result


def wants_suggestions(settings, request, result) -> bool:
    return bool(
        getattr(settings, "rag_suggestions_enabled", False)
        and not result.citations
        and not request.attribute_key
        and not request.passage_id
        and (request.page or 1) == 1
        and not NO_SUGGESTIONS & set(result.reason_codes)
    )


def did_you_mean(db, storage, settings, request, result, similarity=None):
    """Suggestions for an empty keyword result, or ``None`` when not offered.

    Any embedding failure yields no suggestions; the keyword result stands.
    """
    if not wants_suggestions(settings, request, result):
        return None
    similarity = similarity or hybrid.embedding_similarity(settings)
    if similarity is None:
        return None
    try:
        pool = admissible_pool(db, storage, settings, request)
        return suggest(pool, similarity, request.question) or None
    except Exception:  # noqa: BLE001 - suggestions are optional
        return None
