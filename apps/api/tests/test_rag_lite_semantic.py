"""Semantic fallback measurement: same admissible pool and gates as keyword search."""

import pytest
from test_demo_corpus import URL, ask, demo  # noqa: F401 - pytest fixture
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


# Stage 33: "did you mean" suggestions. Never evidence; picking one runs an
# exact search over the same admissible pool.


@pytest.fixture
def suggestions_on(demo, monkeypatch):  # noqa: F811
    from app.services.rag_lite import hybrid

    monkeypatch.setattr(settings, "rag_suggestions_enabled", True)
    monkeypatch.setattr(
        hybrid, "embedding_similarity", lambda _settings: hybrid.ngram_similarity
    )
    return demo


MISS = "how tall is the top of the embankment"


def test_suggestions_are_off_by_default(demo):  # noqa: F811
    client, _, corpus = demo
    result = ask(client, corpus, MISS, corpus.main_dam)
    assert result["status"] == "NOT_ENOUGH_EVIDENCE"
    assert result["suggestions"] is None


def test_confirmed_suggestions_return_exactly_the_suggested_evidence(suggestions_on):
    client, _, corpus = suggestions_on
    result = ask(client, corpus, MISS, corpus.main_dam)
    assert result["status"] == "NOT_ENOUGH_EVIDENCE" and not result["citations"]
    suggestions = result["suggestions"]
    kinds = [s["kind"] for s in suggestions]
    assert kinds == sorted(kinds, key=["field", "passage"].index)
    assert 1 <= kinds.count("field") <= 3 and 1 <= kinds.count("passage") <= 3
    pages = [(s["document_title"], s["page"]) for s in suggestions if s["page"]]
    assert len(pages) == len(set(pages))
    for s in suggestions:
        if s["kind"] == "field":
            confirmed = ask(
                client,
                corpus,
                s["question"],
                corpus.main_dam,
                query_type="attribute",
                attribute_key=s["attribute_key"],
            )
            assert [c["attribute_key"] for c in confirmed["citations"]] == [
                s["attribute_key"]
            ]
        else:
            confirmed = ask(
                client,
                corpus,
                s["question"],
                corpus.main_dam,
                query_type="document",
                passage_id=s["passage_id"],
            )
            assert [c["citation_id"] for c in confirmed["citations"]] == [
                s["passage_id"]
            ]
            assert confirmed["citations"][0]["page"] == s["page"]
            assert any("suggested passage" in x for x in confirmed["limitations"])
            assert s["question"] == MISS
        assert confirmed["suggestions"] is None


def test_no_suggestions_for_hits_refusals_or_later_pages(suggestions_on):
    client, _, corpus = suggestions_on
    hit = ask(client, corpus, "crest elevation", corpus.main_dam)
    assert hit["citations"] and hit["suggestions"] is None
    refused = ask(client, corpus, "Is this structure safe to operate today?")
    assert refused["suggestions"] is None
    mismatch = ask(client, corpus, "spillway discharge", corpus.main_dam)
    assert "SCOPE_MISMATCH" in mismatch["reason_codes"]
    assert mismatch["suggestions"] is None
    later = ask(client, corpus, MISS, corpus.main_dam, page=2, page_size=5)
    assert later["suggestions"] is None


def test_suggestions_respect_query_type_and_numbers(suggestions_on):
    client, _, corpus = suggestions_on
    fields = ask(client, corpus, MISS, corpus.main_dam, query_type="attribute")
    assert {s["kind"] for s in fields["suggestions"]} == {"field"}
    corpus_wide = ask(client, corpus, MISS)
    assert {s["kind"] for s in corpus_wide["suggestions"]} == {"passage"}
    numbered = ask(client, corpus, "embankment top, 42.5 m?", corpus.main_dam)
    assert numbered["suggestions"] and all(
        "42.5" in (s["excerpt"] or "") or s["kind"] == "field"
        for s in numbered["suggestions"]
    )
    assert (
        ask(client, corpus, "embankment top, 77.7 m?", corpus.main_dam)["suggestions"]
        is None
    )


def test_embedding_failure_keeps_the_keyword_result(demo, monkeypatch):  # noqa: F811
    from app.services.rag_lite import hybrid

    client, _, corpus = demo
    monkeypatch.setattr(settings, "rag_suggestions_enabled", True)
    monkeypatch.setattr(hybrid, "embedding_similarity", lambda _settings: None)
    unavailable = ask(client, corpus, MISS, corpus.main_dam)

    def broken(question, texts):
        raise hybrid.EmbeddingUnavailable("down")

    monkeypatch.setattr(hybrid, "embedding_similarity", lambda _settings: broken)
    failed = ask(client, corpus, MISS, corpus.main_dam)
    for result in (unavailable, failed):
        assert result["status"] == "NOT_ENOUGH_EVIDENCE"
        assert result["suggestions"] is None


def test_passage_id_opens_only_admissible_passages(demo):  # noqa: F811
    from app.services.rag_lite.indexer import inspect_document, load_allowlist
    from app.services.rag_lite.retriever import documents_for_reservoir

    client, db, corpus = demo
    bogus = ask(
        client,
        corpus,
        "anything",
        query_type="document",
        passage_id="doc-" + "0" * 64,
    )
    assert bogus["status"] == "NOT_ENOUGH_EVIDENCE" and not bogus["citations"]
    allowlist = load_allowlist(settings.rag_lite_allowlist_path)
    instructional = [
        f"doc-{chunk['chunk_id']}"
        for doc in documents_for_reservoir(db, corpus.reservoir.id)
        for chunk in (
            inspect_document(corpus.storage, settings, doc, allowlist)[0] or {}
        ).get("chunks", [])
        if any(phrase in fold(chunk["text"]) for phrase in UNSUPPORTED[15:])
    ]
    assert instructional
    for passage_id in instructional:
        opened = ask(
            client, corpus, "anything", query_type="document", passage_id=passage_id
        )
        assert not opened["citations"]


def test_passage_id_requires_a_document_search(demo):  # noqa: F811
    client, _, corpus = demo
    body = {
        "question": "anything",
        "reservoir_id": str(corpus.reservoir.id),
        "all_authorized_docs": True,
        "passage_id": "doc-" + "0" * 64,
    }
    assert client.post(URL, json=body).status_code == 422
    body["query_type"] = "document"
    body["passage_id"] = "doc-../../etc"
    assert client.post(URL, json=body).status_code == 422
