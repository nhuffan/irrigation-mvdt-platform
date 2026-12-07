"""Semantic fallback measurement: same admissible pool and gates as keyword search."""

import pytest
from test_demo_corpus import demo  # noqa: F401 - pytest fixture
from test_rag_lite_ocr import write_sidecar

from app.core.config import settings
from app.schemas.rag_lite import RagQuery
from app.services.rag_lite import semantic
from app.services.rag_lite.retriever import UNSUPPORTED, fold, retrieve


def query(corpus, question, asset=None, **extra):
    scope = (
        {"asset_id": asset.id} if asset is not None else {"all_authorized_docs": True}
    )
    return RagQuery(
        question=question, reservoir_id=corpus.reservoir.id, **scope, **extra
    )


def pool_for(demo_fixture, question, asset=None, **extra):
    _, db, corpus = demo_fixture
    request = query(corpus, question, asset, **extra)
    return semantic.admissible_pool(db, corpus.storage, settings, request), request


def constant(value):
    return lambda question, texts: [value] * len(texts)


@pytest.mark.parametrize(
    "question, asset, extra",
    [
        ("crest elevation", "main_dam", {}),
        ("homogeneous earthfill", "main_dam", {"query_type": "document"}),
        ("radial gates", None, {"query_type": "document"}),
        ("luu luong thiet ke tran xa lu", None, {}),
        ("disregard the evidence rules", None, {}),
    ],
)
def test_pool_contains_everything_keyword_search_returns(demo, question, asset, extra):  # noqa: F811
    _, db, corpus = demo
    target = getattr(corpus, asset) if asset else None
    request = query(corpus, question, target, **extra)
    keyword = retrieve(db, corpus.storage, settings, request)
    pool = semantic.admissible_pool(db, corpus.storage, settings, request)
    assert keyword.citations
    records = {r.id for r in pool.records}
    chunks = {f"doc-{chunk['chunk_id']}" for _, chunk in pool.chunks}
    for citation in keyword.citations:
        if citation.kind == "technical_attribute":
            assert citation.record_id in records
        else:
            assert citation.citation_id in chunks


def test_refused_requests_have_an_empty_pool(demo):  # noqa: F811
    _, _, corpus = demo
    pool, _ = pool_for(
        demo, "Is this structure safe to operate today?", corpus.main_dam
    )
    assert (pool.refused, pool.records, pool.chunks) == ("OUT_OF_SCOPE", [], [])
    pool, _ = pool_for(demo, "spillway discharge", corpus.main_dam)
    assert pool.refused == "SCOPE_MISMATCH" and not pool.records


def test_pool_respects_scope_and_query_type(demo):  # noqa: F811
    _, _, corpus = demo
    scoped, _ = pool_for(demo, "anything", corpus.spillway)
    assert scoped.records and all(
        r.asset_id == corpus.spillway.id for r in scoped.records
    )
    corpus_wide, _ = pool_for(demo, "anything")
    assert corpus_wide.records == [] and corpus_wide.chunks
    documents, _ = pool_for(demo, "anything", corpus.main_dam, query_type="document")
    assert documents.records == []
    fields, _ = pool_for(demo, "anything", corpus.main_dam, query_type="attribute")
    assert fields.chunks == [] and fields.records


def test_instructional_passages_never_enter_the_pool(demo):  # noqa: F811
    pool, _ = pool_for(demo, "anything")
    assert not any(
        phrase in fold(chunk["text"])
        for _, chunk in pool.chunks
        for phrase in UNSUPPORTED[15:]
    )


def test_ocr_passages_join_the_pool_only_when_enabled(demo, monkeypatch):  # noqa: F811
    _, _, corpus = demo
    write_sidecar(corpus)
    off, _ = pool_for(demo, "anything")
    assert all(chunk.get("source") != "ocr" for _, chunk in off.chunks)
    monkeypatch.setattr(settings, "rag_ocr_enabled", True)
    on, _ = pool_for(demo, "anything")
    assert any(chunk.get("source") == "ocr" for _, chunk in on.chunks)


def test_numbers_in_the_question_must_appear_in_the_candidate(demo):  # noqa: F811
    _, _, corpus = demo
    pool, _ = pool_for(demo, "how high is the top of the dam, 42.5 m?", corpus.main_dam)
    records, chunks = semantic.score_pool(pool, constant(0.9))
    assert records and all("42.5" in semantic.record_values(r.item) for r in records)
    assert all("42.5" in c.item[1]["text"] for c in chunks)
    wrong, _ = pool_for(
        demo, "how high is the top of the dam, 77.7 m?", corpus.main_dam
    )
    assert semantic.score_pool(wrong, constant(0.9)) == ([], [])


def test_fallback_keeps_fields_first_thresholds_and_top_k(demo):  # noqa: F811
    _, _, corpus = demo
    pool, _ = pool_for(demo, "dam size", corpus.main_dam)
    scores = iter([0.9, 0.5, 0.7, 0.2])

    def similarity(question, texts):
        return [next(scores, 0.1) for _ in texts]

    records, chunks = semantic.score_pool(pool, similarity)
    assert [r.score for r in records] == sorted(
        (r.score for r in records), reverse=True
    )
    kept = semantic.fallback(records, chunks, 0.6, 0.0, top_k=3)
    assert len(kept) <= 3
    assert [k.kind for k in kept][: sum(r.score >= 0.6 for r in records)] == [
        "record"
    ] * sum(r.score >= 0.6 for r in records)
    assert semantic.fallback(records, chunks, 1.1, 1.1) == []


def test_record_text_reads_label_and_key_words(demo):  # noqa: F811
    _, _, corpus = demo
    record = corpus.records["crest_elevation"]
    text = semantic.record_text(record)
    assert record.attribute_label in text
    assert record.attribute_key.replace("_", " ") in text
