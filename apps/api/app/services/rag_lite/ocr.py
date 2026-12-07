"""Opt-in OCR sidecar for scanned pages of authorized PDFs.

Machine-read text is kept apart from the extracted-text index:

- It lives in ``{document_id}.ocr.json`` next to the page index; the page index,
  corpus manifest, allowlist and section scope pins are never modified.
- Only documents without a reviewed section profile are eligible, and only the
  pages on which text extraction found no characters are read.
- Each page carries the engine's confidence; pages below ``MIN_CONFIDENCE``
  (drawings, stamps, handwriting) are recorded but not searchable.
- Every chunk is marked ``"source": "ocr"``. Retrieval may show such passages
  as evidence, labelled as machine-read, but they are never sent to a
  generation model: a misread digit would otherwise pass the number check,
  which compares the answer with that same text.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

from app.services.rag_lite.indexer import CHUNK_CHARS, MAX_PAGES, digest

VERSION = "rag-lite-ocr-v1"
MIN_CONFIDENCE = 0.85
MIN_CHARACTERS = 40
PAGE_TIMEOUT_SECONDS = 60
HELPER_SOURCE = Path(__file__).resolve().parents[3] / "scripts/ocr/vision_ocr.swift"


class OcrUnavailable(RuntimeError):
    pass


def sidecar_path(directory: Path, doc) -> Path:
    return directory / f"{doc.id}.ocr.json"


def eligible_pages(index) -> list[int]:
    """Pages a reviewed-scope-free index could not read at all."""
    if "profile" in index or "included_pages" in index:
        return []
    return [p["page"] for p in index["coverage"] if p["characters"] == 0]


def chunk_identity(document_id: str, checksum: str, page: int, offset: int, sha):
    return digest(f"{VERSION}:{document_id}:{checksum}:{page}:{offset}:{sha}".encode())


def chunks_for_page(document_id, checksum, page, text, confidence):
    normalized = re.sub(r"\s+", " ", text).strip()
    if len(normalized) < MIN_CHARACTERS or confidence < MIN_CONFIDENCE:
        return []
    result = []
    for offset in range(0, len(normalized), CHUNK_CHARS):
        excerpt = normalized[offset : offset + CHUNK_CHARS]
        sha = digest(excerpt.encode())
        result.append(
            {
                "chunk_id": chunk_identity(document_id, checksum, page, offset, sha),
                "page": page,
                "offset": offset,
                "text": excerpt,
                "sha256": sha,
                "source": "ocr",
                "confidence": round(confidence, 4),
            }
        )
    return result


def build_sidecar(doc, index, ocr_result: dict) -> dict:
    """Turn an engine result for ``eligible_pages(index)`` into a sidecar."""
    wanted = eligible_pages(index)
    pages = {p["page"]: p for p in ocr_result["pages"]}
    if sorted(pages) != wanted:
        raise ValueError("OCR_PAGES_MISMATCH")
    coverage, chunks = [], []
    for number in wanted:
        page = pages[number]
        confidence = float(page["confidence"])
        if not 0 <= confidence <= 1:
            raise ValueError("OCR_CONFIDENCE_INVALID")
        pieces = chunks_for_page(
            str(doc.id), doc.checksum_sha256, number, page["text"], confidence
        )
        coverage.append(
            {
                "page": number,
                "characters": len(page["text"].strip()),
                "confidence": round(confidence, 4),
                "indexed": bool(pieces),
            }
        )
        chunks.extend(pieces)
    return {
        "version": VERSION,
        "document_id": str(doc.id),
        "source_id": str(doc.source_id),
        "checksum_sha256": doc.checksum_sha256,
        "page_count": index["page_count"],
        "engine": {
            "name": str(ocr_result["engine"]),
            "version": str(ocr_result["engine_version"]),
            "languages": [str(v) for v in ocr_result["languages"]],
        },
        "min_confidence": MIN_CONFIDENCE,
        "coverage": coverage,
        "chunks": chunks,
    }


def load_sidecar(path: Path, doc, index) -> dict:
    """Validate a sidecar against the document and its current page index."""
    value = json.loads(path.read_text())
    wanted = eligible_pages(index)
    if (
        value["version"] != VERSION
        or value["document_id"] != str(doc.id)
        or value["source_id"] != str(doc.source_id)
        or value["checksum_sha256"] != doc.checksum_sha256
        or value["page_count"] != index["page_count"]
        or not 0 < value["page_count"] <= MAX_PAGES
        or [p["page"] for p in value["coverage"]] != wanted
    ):
        raise ValueError("STALE_OCR")
    indexed = {p["page"] for p in value["coverage"] if p["indexed"]}
    for chunk in value["chunks"]:
        if (
            chunk.get("source") != "ocr"
            or chunk["page"] not in indexed
            or not MIN_CONFIDENCE <= chunk["confidence"] <= 1
            or len(chunk["text"]) > CHUNK_CHARS
            or digest(chunk["text"].encode()) != chunk["sha256"]
            or chunk_identity(
                str(doc.id),
                doc.checksum_sha256,
                chunk["page"],
                chunk["offset"],
                chunk["sha256"],
            )
            != chunk["chunk_id"]
        ):
            raise ValueError("INVALID_OCR_CHUNK")
    return value


def ocr_chunks(directory: Path, doc, index) -> tuple[list[dict], bool]:
    """``(chunks, stale)``: OCR chunks if a valid sidecar exists."""
    sidecar, stale = read_sidecar(directory, doc, index)
    return (sidecar["chunks"] if sidecar else []), stale


def read_sidecar(directory: Path, doc, index) -> tuple[dict | None, bool]:
    path = sidecar_path(directory, doc)
    if not eligible_pages(index) or not path.exists():
        return None, False
    try:
        return load_sidecar(path, doc, index), False
    except (OSError, ValueError, KeyError, TypeError):
        return None, True


def apply(settings, doc, index, issues: list[str]):
    """``(extra_chunks, issues, stale)`` for one inspected document.

    With OCR enabled and a valid sidecar, scanned pages become searchable:
    ``IMAGE_ONLY`` is replaced by ``OCR_TEXT``, and ``EXTRACTION_LIMITED`` is
    added while any scanned page stays unreadable. Otherwise nothing changes.
    """
    if not index or not getattr(settings, "rag_ocr_enabled", False):
        return [], issues, False
    sidecar, stale = read_sidecar(settings.rag_lite_index_dir, doc, index)
    if not sidecar or not sidecar["chunks"]:
        return [], issues, stale
    updated = [code for code in issues if code != "IMAGE_ONLY"] + ["OCR_TEXT"]
    if not all(p["indexed"] for p in sidecar["coverage"]):
        updated.append("EXTRACTION_LIMITED")
    return sidecar["chunks"], list(dict.fromkeys(updated)), False


class VisionEngine:
    """Apple Vision OCR through the bundled Swift helper (macOS only)."""

    def __init__(self, executable: Path | None = None):
        self.command = (
            [str(executable)]
            if executable
            else [shutil.which("swift") or "", str(HELPER_SOURCE)]
        )
        if not self.command[0]:
            raise OcrUnavailable("Apple Vision OCR needs macOS with Swift")

    def read(self, data: bytes, pages: list[int]) -> dict:
        completed = subprocess.run(
            [*self.command, *map(str, pages)],
            input=data,
            capture_output=True,
            timeout=60 + PAGE_TIMEOUT_SECONDS * len(pages),
            check=False,
        )
        if completed.returncode:
            raise OcrUnavailable(completed.stderr.decode(errors="replace").strip()[:80])
        result = json.loads(completed.stdout)
        if not isinstance(result, dict) or not isinstance(result.get("pages"), list):
            raise OcrUnavailable("Invalid OCR output")
        return result
