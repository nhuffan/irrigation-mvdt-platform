"""Opt-in hybrid re-ranking: order may change, evidence and scope never do."""

import json

import httpx
import pytest
from test_demo_corpus import ask, demo  # noqa: F401 - pytest fixture

from app.core.config import settings
from app.services.rag_lite import hybrid
from app.services.rag_lite.hybrid import EmbeddingUnavailable, OllamaEmbedder


def row(phrase, score, page, text):
    return (phrase, score, f"doc-{page}", {"page": page, "text": text})


def test_embedding_is_deterministic_normalized_and_accent_folded():
    left = hybrid.embed("Cao trình đỉnh đập")
    assert left == hybrid.embed("Cao trình đỉnh đập")
    assert abs(sum(v * v for v in left.values()) - 1) < 1e-9
    assert hybrid.cosine(left, hybrid.embed("cao trinh dinh dap")) == pytest.approx(1)
    assert hybrid.embed("") == {}


def test_rerank_keeps_exact_phrase_tier_first_and_the_same_rows():
    ranked = [
        row(True, 1.0, 1, "spillway gate pressure"),
        row(False, 2.0, 2, "unrelated words entirely"),
        row(False, 1.0, 3, "crest elevation of the main dam"),
    ]
    result = hybrid.rerank(ranked, "crest elevation main dam")
    assert result[0] is ranked[0]
    assert sorted(id(r) for r in result) == sorted(id(r) for r in ranked)
    assert {r[3]["page"] for r in result[1:]} == {2, 3}


def test_rerank_is_identity_for_fewer_than_two_rows():
    single = [row(True, 1.0, 1, "x")]
    assert hybrid.rerank(single, "x") is single


@pytest.mark.parametrize(
    "question, asset, extra",
    [
        ("homogeneous earthfill", "main_dam", {"query_type": "document"}),
        ("luu luong thiet ke tran xa lu", None, {}),
        ("radial gates", "spillway", {"query_type": "document"}),
        ("filtered prompt-injection probe", None, {}),
        ("current condition of the demo main dam", None, {}),
    ],
)
def test_hybrid_never_changes_evidence_status_or_reasons(
    demo,  # noqa: F811
    monkeypatch,
    question,
    asset,
    extra,
):
    client, _, corpus = demo
    target = getattr(corpus, asset) if asset else None
    monkeypatch.setattr(settings, "rag_hybrid_enabled", False)
    keyword = ask(client, corpus, question, target, **extra)
    monkeypatch.setattr(settings, "rag_hybrid_enabled", True)
    hybrid_result = ask(client, corpus, question, target, **extra)
    assert {c["citation_id"] for c in hybrid_result["citations"]} == {
        c["citation_id"] for c in keyword["citations"]
    }
    assert (hybrid_result["status"], hybrid_result["reason_codes"]) == (
        keyword["status"],
        keyword["reason_codes"],
    )


def test_hybrid_is_off_by_default():
    from app.core.config import Settings

    assert (
        Settings(_env_file=None, database_url="postgresql://unused").rag_hybrid_enabled
        is False
    )


# --- Embedding-model backend (Ollama, local only) --------------------------


def by_page(scores):
    """A fake similarity that scores each passage by its page in ``scores``."""

    def similarity(question, texts):
        return [scores[text] for text in texts]

    return similarity


def test_rerank_with_model_similarity_reorders_only_inside_a_tier():
    ranked = [
        row(True, 1.0, 1, "a"),
        row(False, 3.0, 2, "b"),
        row(False, 2.0, 3, "c"),
        row(False, 1.0, 4, "d"),
    ]
    result = hybrid.rerank(ranked, "q", by_page({"a": 0, "b": 0.1, "c": 0.2, "d": 0.9}))
    assert result[0] is ranked[0]
    assert [r[3]["page"] for r in result[1:]] == [2, 4, 3]


@pytest.mark.parametrize(
    "error", [EmbeddingUnavailable("x"), httpx.ConnectError("x"), ValueError("x")]
)
def test_rerank_keeps_keyword_order_when_the_model_fails(error):
    ranked = [row(False, 2.0, 1, "a"), row(False, 1.0, 2, "b")]

    def failing(question, texts):
        raise error

    assert hybrid.rerank(ranked, "q", failing) is ranked


def test_rerank_keeps_keyword_order_without_a_usable_backend():
    ranked = [row(False, 2.0, 1, "a"), row(False, 1.0, 2, "b")]
    assert hybrid.rerank(ranked, "q", None) is ranked


def test_similarity_backend_selection(monkeypatch):
    monkeypatch.setattr(settings, "rag_hybrid_backend", "ngram")
    assert hybrid.similarity_for(settings) is hybrid.ngram_similarity
    monkeypatch.setattr(settings, "rag_hybrid_backend", "ollama")
    for model in ("", "team/remote-model", "bge-m3:cloud"):
        monkeypatch.setattr(settings, "rag_embedding_model", model)
        assert hybrid.similarity_for(settings) is None
    monkeypatch.setattr(settings, "rag_hybrid_backend", "unknown")
    assert hybrid.similarity_for(settings) is None


def test_backend_defaults_to_local_ngrams():
    from app.core.config import Settings

    config = Settings(_env_file=None, database_url="postgresql://unused")
    assert (config.rag_hybrid_backend, config.rag_embedding_model) == (
        "ngram",
        "bge-m3",
    )


class FakeOllama:
    def __init__(self, capabilities=("embedding",), remote=False, count_delta=0):
        self.capabilities = list(capabilities)
        self.remote = remote
        self.count_delta = count_delta
        self.requests = []

    def handler(self, request):
        assert request.url.host == "127.0.0.1"
        body = json.loads(request.content)
        self.requests.append((request.url.path, body))
        if request.url.path == "/api/show":
            assert body["model"] == "bge-m3:local"
            details = {"capabilities": self.capabilities}
            if self.remote:
                details["remote_host"] = "https://example.invalid"
            return httpx.Response(200, json=details)
        vectors = [[1.0, float(len(text))] for text in body["input"]]
        return httpx.Response(
            200, json={"embeddings": vectors[: len(vectors) + self.count_delta]}
        )

    def install(self, monkeypatch):
        real_client = httpx.Client

        def client(**kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False
            return real_client(transport=httpx.MockTransport(self.handler), **kwargs)

        monkeypatch.setattr(hybrid.httpx, "Client", client)
        return self


def test_ollama_embedder_uses_loopback_local_model_and_caches(monkeypatch):
    fake = FakeOllama().install(monkeypatch)
    embedder = OllamaEmbedder("bge-m3", 5)
    first = embedder.similarity("q", ["ab", "abcd"])
    second = embedder.similarity("q", ["ab", "abcd"])
    assert first == second and len(first) == 2
    paths = [path for path, _ in fake.requests]
    assert paths == ["/api/show", "/api/embed"]
    assert fake.requests[1][1]["model"] == "bge-m3:local"


@pytest.mark.parametrize(
    "fake",
    [
        FakeOllama(capabilities=("completion",)),
        FakeOllama(remote=True),
        FakeOllama(count_delta=-1),
    ],
)
def test_ollama_embedder_refuses_unsuitable_models_and_bad_responses(monkeypatch, fake):
    fake.install(monkeypatch)
    with pytest.raises(EmbeddingUnavailable):
        OllamaEmbedder("bge-m3", 5).similarity("q", ["a", "b"])


@pytest.mark.parametrize(
    "question, asset, extra",
    [
        ("homogeneous earthfill", "main_dam", {"query_type": "document"}),
        ("luu luong thiet ke tran xa lu", None, {}),
        ("radial gates", "spillway", {"query_type": "document"}),
        ("filtered prompt-injection probe", None, {}),
        ("current condition of the demo main dam", None, {}),
    ],
)
@pytest.mark.parametrize("model_works", [True, False])
def test_model_backend_never_changes_evidence_status_or_reasons(
    demo,  # noqa: F811
    monkeypatch,
    question,
    asset,
    extra,
    model_works,
):
    client, _, corpus = demo
    target = getattr(corpus, asset) if asset else None
    monkeypatch.setattr(settings, "rag_hybrid_enabled", False)
    keyword = ask(client, corpus, question, target, **extra)

    def fake_similarity(self, question, texts):
        if not model_works:
            raise EmbeddingUnavailable("offline")
        return [-len(text) for text in texts]

    monkeypatch.setattr(OllamaEmbedder, "similarity", fake_similarity)
    monkeypatch.setattr(settings, "rag_hybrid_enabled", True)
    monkeypatch.setattr(settings, "rag_hybrid_backend", "ollama")
    monkeypatch.setattr(settings, "rag_embedding_model", "bge-m3")
    model = ask(client, corpus, question, target, **extra)
    assert {c["citation_id"] for c in model["citations"]} == {
        c["citation_id"] for c in keyword["citations"]
    }
    assert (model["status"], model["reason_codes"]) == (
        keyword["status"],
        keyword["reason_codes"],
    )
    if not model_works:
        assert [c["citation_id"] for c in model["citations"]] == [
            c["citation_id"] for c in keyword["citations"]
        ]
