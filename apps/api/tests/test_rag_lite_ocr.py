"""Opt-in OCR sidecar: scanned pages become labelled, evidence-only passages."""

import json
import stat

import pytest
from test_demo_corpus import FakeProvider, ask, demo, grounded  # noqa: F401

from app.core.config import Settings, settings
from app.services.rag_lite import ocr
from app.services.rag_lite.answer import generate_answer
from app.services.rag_lite.indexer import atomic_json, load_index

OCR_TEXT = (
    "SYNTHETIC DEMO DATA - not research evidence. Scanned inspection note: "
    "gallery drainage pipe diameter 300 mm, cleaned during the dry season."
)


def engine_result(pages, confidence=0.95, text=OCR_TEXT):
    return {
        "engine": "fake",
        "engine_version": "test",
        "languages": ["vi-VT", "en-US"],
        "pages": [
            {"page": page, "text": text, "lines": 2, "confidence": confidence}
            for page in pages
        ],
    }


def scan_index(corpus):
    doc = corpus.scan_doc
    return doc, load_index(settings.rag_lite_index_dir / f"{doc.id}.json", doc)


def write_sidecar(corpus, **kwargs):
    doc, index = scan_index(corpus)
    sidecar = ocr.build_sidecar(
        doc, index, engine_result(ocr.eligible_pages(index), **kwargs)
    )
    atomic_json(ocr.sidecar_path(settings.rag_lite_index_dir, doc), sidecar)
    return sidecar


@pytest.fixture
def ocr_on(demo, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "rag_ocr_enabled", True)
    return demo


def test_ocr_is_off_by_default():
    config = Settings(_env_file=None, database_url="postgresql://unused")
    assert config.rag_ocr_enabled is False


def test_only_unprofiled_pages_without_text_are_eligible():
    coverage = [
        {"page": 1, "characters": 0, "indexed": False},
        {"page": 2, "characters": 900, "indexed": True},
        {"page": 3, "characters": 0, "indexed": False},
    ]
    assert ocr.eligible_pages({"coverage": coverage}) == [1, 3]
    assert ocr.eligible_pages({"coverage": coverage, "profile": "x"}) == []
    assert ocr.eligible_pages({"coverage": coverage, "included_pages": [1]}) == []


def test_sidecar_round_trip_and_confidence_gate(demo):  # noqa: F811
    _, _, corpus = demo
    doc, index = scan_index(corpus)
    sidecar = write_sidecar(corpus)
    path = ocr.sidecar_path(settings.rag_lite_index_dir, doc)
    loaded = ocr.load_sidecar(path, doc, index)
    assert loaded == json.loads(json.dumps(sidecar))
    assert {c["source"] for c in loaded["chunks"]} == {"ocr"}
    assert loaded["engine"]["languages"] == ["vi-VT", "en-US"]

    low = ocr.build_sidecar(doc, index, engine_result([1], confidence=0.6))
    assert low["chunks"] == []
    assert low["coverage"][0]["indexed"] is False
    assert low["coverage"][0]["characters"] > 0

    with pytest.raises(ValueError, match="OCR_PAGES_MISMATCH"):
        ocr.build_sidecar(doc, index, engine_result([1, 2]))
    with pytest.raises(ValueError, match="OCR_CONFIDENCE_INVALID"):
        ocr.build_sidecar(doc, index, engine_result([1], confidence=1.5))


@pytest.mark.parametrize(
    "tamper",
    [
        lambda s: s["chunks"][0].update(text=s["chunks"][0]["text"] + " 999 m"),
        lambda s: s["chunks"][0].update(confidence=0.5),
        lambda s: s["chunks"][0].update(source="text"),
        lambda s: s.update(checksum_sha256="0" * 64),
        lambda s: s.update(version="rag-lite-ocr-v0"),
        lambda s: s["coverage"][0].update(page=2),
    ],
)
def test_tampered_or_stale_sidecar_is_ignored(ocr_on, tamper):
    client, _, corpus = ocr_on
    sidecar = write_sidecar(corpus)
    tamper(sidecar)
    atomic_json(ocr.sidecar_path(settings.rag_lite_index_dir, corpus.scan_doc), sidecar)
    result = ask(client, corpus, "drainage pipe diameter")
    assert all(c.get("extraction") != "ocr" for c in result["citations"])
    assert "OCR_TEXT" not in result["reason_codes"]
    assert any("OCR sidecar is stale" in item for item in result["limitations"])


def test_scanned_page_is_not_searched_without_opt_in(demo):  # noqa: F811
    client, _, corpus = demo
    write_sidecar(corpus)
    result = ask(client, corpus, "drainage pipe diameter")
    assert result["citations"] == []
    assert "IMAGE_ONLY" in result["reason_codes"]
    assert "OCR_TEXT" not in result["reason_codes"]


def test_ocr_passage_is_labelled_evidence_with_its_page_and_confidence(ocr_on):
    client, _, corpus = ocr_on
    write_sidecar(corpus)
    result = ask(client, corpus, "drainage pipe diameter")
    [citation] = result["citations"]
    assert citation["document_id"] == str(corpus.scan_doc.id)
    assert (citation["page"], citation["extraction"]) == (1, "ocr")
    assert citation["ocr_confidence"] == pytest.approx(0.95)
    assert "OCR_TEXT" in result["reason_codes"]
    assert "IMAGE_ONLY" not in result["reason_codes"]
    assert any("machine-read (OCR)" in item for item in result["limitations"])

    text = ask(client, corpus, "homogeneous earthfill")
    assert {c["extraction"] for c in text["citations"]} == {"text"}
    assert all(c["ocr_confidence"] is None for c in text["citations"])


def test_low_confidence_pages_stay_unsearchable(ocr_on):
    client, _, corpus = ocr_on
    write_sidecar(corpus, confidence=0.6)
    result = ask(client, corpus, "drainage pipe diameter")
    assert result["citations"] == []
    assert "IMAGE_ONLY" in result["reason_codes"]


def test_ocr_keeps_the_all_keywords_rule(ocr_on):
    client, _, corpus = ocr_on
    write_sidecar(corpus)
    assert ask(client, corpus, "drainage pipe tunnel")["citations"] == []


def test_ocr_passages_are_never_sent_to_the_model(ocr_on):
    _, db, corpus = ocr_on
    write_sidecar(corpus)
    request, evidence = grounded(corpus, db, "drainage pipe diameter")
    cid = evidence.citations[0].citation_id
    provider = FakeProvider(
        lambda _: {"answer": f"The pipe is 300 mm [{cid}].", "citation_ids": [cid]}
    )
    result = generate_answer(
        request,
        evidence.model_copy(deep=True),
        evidence.citations,
        provider,
        max_context_chars=12000,
    )
    assert provider.prompts == []
    assert (result.status, result.answer) == ("GENERATION_UNAVAILABLE", None)
    assert result.citations == evidence.citations
    screening = next(c for c in result.trace.checks if c.name == "screening")
    assert screening.status == "failed"
    assert "1 machine-read (OCR) passage(s)" in screening.detail


def test_coverage_counts_ocr_pages_instead_of_image_only(ocr_on):
    client, _, corpus = ocr_on
    url = "/api/v1/experimental/rag-lite/coverage"
    params = {"reservoir_id": str(corpus.reservoir.id)}
    before = client.get(url, params=params).json()
    write_sidecar(corpus)
    after = client.get(url, params=params).json()
    assert after["image_only_documents"] == before["image_only_documents"] - 1
    assert after["searchable_documents"] == before["searchable_documents"] + 1
    assert (after["ocr_documents"], after["ocr_pages"]) == (1, 1)


def fake_helper(tmp_path, body: str, code: int = 0):
    script = tmp_path / "fake-ocr"
    script.write_text(f"#!/bin/sh\ncat > /dev/null\n{body}\nexit {code}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_vision_engine_reads_helper_json_and_rejects_failures(tmp_path):
    payload = json.dumps(engine_result([1]))
    good = ocr.VisionEngine(fake_helper(tmp_path, f"echo '{payload}'"))
    assert good.read(b"%PDF", [1])["pages"][0]["page"] == 1

    failing = ocr.VisionEngine(fake_helper(tmp_path, "echo OCR_FAILED >&2", 2))
    with pytest.raises(ocr.OcrUnavailable, match="OCR_FAILED"):
        failing.read(b"%PDF", [1])

    invalid = ocr.VisionEngine(fake_helper(tmp_path, "echo '[1]'"))
    with pytest.raises(ocr.OcrUnavailable):
        invalid.read(b"%PDF", [1])
