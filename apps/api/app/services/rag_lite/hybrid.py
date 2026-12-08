"""Opt-in hybrid re-ranking for already-admitted PDF passages.

The keyword ranker decides *which* passages are evidence (every meaningful
keyword, numeric literal, diacritic and concept constraint must hold, after
authorization, checksum and section-scope filters). This module only changes
the *order* of that set; it never adds, removes or rescopes a passage.

Two similarity backends:

- ``ngram`` (default): local, deterministic character n-gram vectors over
  folded text (no model download, no network, no persisted state).
- ``ollama``: a pretrained multilingual embedding model served by Ollama on
  loopback only (``:local`` model reference, remote models refused). Vectors
  are kept in a bounded in-process cache, never persisted. Any failure falls
  back to the keyword order, so the backend can only reorder, never block.

Within each exact-phrase tier the keyword rank and the vector rank are combined
by reciprocal rank fusion (RRF), so an exact normalized phrase match still
ranks first.
"""

import hashlib
import json
import logging
import math
import re
import zlib
from collections import Counter, OrderedDict
from collections.abc import Callable, Sequence
from itertools import groupby
from threading import Lock
from time import monotonic

import httpx

from app.services.rag_lite.providers import OLLAMA_ORIGIN
from app.services.rag_lite.vocabulary import folded

DIMENSIONS = 4096
NGRAM_SIZES = (3, 4, 5)
RRF_K = 60

EMBED_BATCH = 16
EMBED_RESPONSE_LIMIT = 16 * 1024 * 1024
EMBED_CACHE_SIZE = 4096

logger = logging.getLogger(__name__)

Similarity = Callable[[str, Sequence[str]], list[float]]


def embed(text: str) -> dict[int, float]:
    words = re.findall(r"[a-z0-9]+", folded(text))
    counts: Counter[int] = Counter()
    for word in words:
        padded = f" {word} "
        for size in NGRAM_SIZES:
            for start in range(max(len(padded) - size + 1, 1)):
                gram = padded[start : start + size]
                counts[zlib.crc32(gram.encode()) % DIMENSIONS] += 1
    vector = {key: 1 + math.log(value) for key, value in counts.items()}
    norm = math.sqrt(sum(value * value for value in vector.values())) or 1.0
    return {key: value / norm for key, value in vector.items()}


def cosine(left: dict[int, float], right: dict[int, float]) -> float:
    if len(left) > len(right):
        left, right = right, left
    return sum(value * right.get(key, 0.0) for key, value in left.items())


def ngram_similarity(question: str, texts: Sequence[str]) -> list[float]:
    query = embed(question)
    return [cosine(query, embed(text)) for text in texts]


def dense_cosine(left: Sequence[float], right: Sequence[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norm if norm else 0.0


class EmbeddingUnavailable(RuntimeError):
    pass


class OllamaEmbedder:
    """Dense embeddings from a local Ollama model, with a bounded memory cache."""

    def __init__(self, model: str, timeout: float):
        if not model or "/" in model or model.endswith(":cloud"):
            raise EmbeddingUnavailable("No local embedding model configured")
        self.model = f"{model}:local"
        self.timeout = timeout
        self._cache: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = Lock()
        self._checked = False

    def _post(self, client: httpx.Client, path: str, body: dict) -> dict:
        with client.stream("POST", path, json=body) as response:
            response.raise_for_status()
            if (
                response.headers.get("Content-Encoding", "identity").lower()
                != "identity"
            ):
                raise EmbeddingUnavailable("Unexpected embedding response encoding")
            raw = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                raw.extend(chunk)
                if len(raw) > EMBED_RESPONSE_LIMIT:
                    raise EmbeddingUnavailable("Embedding response exceeds the limit")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise EmbeddingUnavailable("Invalid embedding response")
        return result

    def _check_local(self, client: httpx.Client) -> None:
        if self._checked:
            return
        details = self._post(client, "/api/show", {"model": self.model})
        capabilities = details.get("capabilities")
        if (
            not isinstance(capabilities, list)
            or "embedding" not in capabilities
            or details.get("remote_host")
            or details.get("remote_model")
        ):
            raise EmbeddingUnavailable("Model is not a local embedding model")
        self._checked = True

    def vectors(self, texts: Sequence[str]) -> list[list[float]]:
        keys = [hashlib.sha256(text.encode()).hexdigest() for text in texts]
        with self._lock:
            missing = list(
                dict.fromkeys(
                    (key, text)
                    for key, text in zip(keys, texts, strict=True)
                    if key not in self._cache
                )
            )
        if missing:
            deadline = monotonic() + self.timeout
            with httpx.Client(
                base_url=OLLAMA_ORIGIN,
                follow_redirects=False,
                trust_env=False,
                timeout=self.timeout,
                headers={"Accept-Encoding": "identity"},
            ) as client:
                self._check_local(client)
                for start in range(0, len(missing), EMBED_BATCH):
                    if monotonic() > deadline:
                        raise EmbeddingUnavailable("Embedding time budget exceeded")
                    batch = missing[start : start + EMBED_BATCH]
                    result = self._post(
                        client,
                        "/api/embed",
                        {
                            "model": self.model,
                            "input": [text for _, text in batch],
                            "truncate": True,
                        },
                    )
                    embeddings = result.get("embeddings")
                    if not isinstance(embeddings, list) or len(embeddings) != len(
                        batch
                    ):
                        raise EmbeddingUnavailable("Embedding count mismatch")
                    with self._lock:
                        for (key, _), vector in zip(batch, embeddings, strict=True):
                            if not isinstance(vector, list) or not vector:
                                raise EmbeddingUnavailable("Invalid embedding vector")
                            self._cache[key] = [float(v) for v in vector]
                            self._cache.move_to_end(key)
                        while len(self._cache) > EMBED_CACHE_SIZE:
                            self._cache.popitem(last=False)
        with self._lock:
            found = [self._cache.get(key) for key in keys]
        if any(vector is None for vector in found):
            raise EmbeddingUnavailable("Embedding evicted before use")
        return found  # type: ignore[return-value]

    def similarity(self, question: str, texts: Sequence[str]) -> list[float]:
        query, *passages = self.vectors([question, *texts])
        return [dense_cosine(query, vector) for vector in passages]


_embedders: dict[tuple[str, float], OllamaEmbedder] = {}
_embedders_lock = Lock()


def similarity_for(settings) -> Similarity | None:
    """The configured similarity, or ``None`` if the backend is unusable."""
    backend = getattr(settings, "rag_hybrid_backend", "ngram")
    if backend == "ngram":
        return ngram_similarity
    if backend != "ollama":
        return None
    return embedding_similarity(settings)


def embedding_similarity(settings) -> Similarity | None:
    """The local Ollama embedding similarity, or ``None`` if unusable."""
    key = (
        getattr(settings, "rag_embedding_model", ""),
        float(getattr(settings, "rag_embedding_timeout_seconds", 5)),
    )
    with _embedders_lock:
        if key not in _embedders:
            try:
                _embedders[key] = OllamaEmbedder(*key)
            except EmbeddingUnavailable:
                return None
        return _embedders[key].similarity


def rerank(
    ranked: list, question: str, similarity: Similarity | None = ngram_similarity
) -> list:
    """Reorder keyword-ranked rows ``(phrase_match, score, doc, chunk)``.

    With no usable similarity, or if it fails, the keyword order is kept.
    """
    if len(ranked) < 2 or similarity is None:
        return ranked
    tiers = [list(tier) for _, tier in groupby(ranked, key=lambda row: row[0])]
    try:
        scores = [
            similarity(question, [row[3]["text"] for row in rows])
            if len(rows) > 1
            else [0.0]
            for rows in tiers
        ]
    except (
        EmbeddingUnavailable,
        httpx.HTTPError,
        OSError,
        ValueError,
        TypeError,
    ) as error:
        logger.warning("Hybrid re-ranking skipped: %s", type(error).__name__)
        return ranked
    result = []
    for rows, similarity_scores in zip(tiers, scores, strict=True):
        vector_rank = {
            index: rank
            for rank, index in enumerate(
                sorted(range(len(rows)), key=lambda i: (-similarity_scores[i], i)), 1
            )
        }
        fused = sorted(
            range(len(rows)),
            key=lambda i: (
                -(1 / (RRF_K + i + 1) + 1 / (RRF_K + vector_rank[i])),
                i,
            ),
        )
        result.extend(rows[i] for i in fused)
    return result
