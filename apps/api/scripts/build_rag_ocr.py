"""Build OCR sidecars for scanned pages of authorized PDFs (macOS, on-device).

Reads the database in a READ ONLY transaction. For every allowlisted document
whose checksum, page index and scope pin are valid, whose index has no reviewed
section profile, and which has pages with no extractable text, the pages are
read with Apple Vision and ``{document_id}.ocr.json`` is written next to the
page index. The page index, corpus manifest, allowlist and pins are not
touched. Output is counts only; no recognised text is printed.
"""

import argparse
import json
from pathlib import Path

from sqlalchemy import select

from app.core.config import settings
from app.db.session import read_only_session
from app.models.media import Document
from app.services.rag_lite import ocr
from app.services.rag_lite.indexer import (
    atomic_json,
    inspect_document,
    load_allowlist,
    read_pdf,
)
from app.services.storage_service import get_storage


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--helper", type=Path, help="Compiled vision_ocr binary (default: swift)"
    )
    parser.add_argument(
        "--force", action="store_true", help="Re-read pages with a valid sidecar"
    )
    args = parser.parse_args()
    engine = ocr.VisionEngine(args.helper)
    storage = get_storage()
    allowlist = load_allowlist(settings.rag_lite_allowlist_path)
    directory = settings.rag_lite_index_dir
    summary = {
        "documents_checked": 0,
        "documents_read": 0,
        "documents_current": 0,
        "pages_read": 0,
        "pages_indexed": 0,
        "pages_below_confidence": 0,
        "chunks": 0,
    }
    with read_only_session() as db:
        for doc in db.scalars(select(Document).order_by(Document.id)):
            index, _ = inspect_document(storage, settings, doc, allowlist)
            if not index or not (pages := ocr.eligible_pages(index)):
                continue
            summary["documents_checked"] += 1
            path = ocr.sidecar_path(directory, doc)
            if not args.force and path.exists():
                _, stale = ocr.ocr_chunks(directory, doc, index)
                if not stale:
                    summary["documents_current"] += 1
                    continue
            data = read_pdf(storage, doc)
            sidecar = ocr.build_sidecar(doc, index, engine.read(data, pages))
            atomic_json(path, sidecar)
            summary["documents_read"] += 1
            summary["pages_read"] += len(sidecar["coverage"])
            summary["pages_indexed"] += sum(p["indexed"] for p in sidecar["coverage"])
            summary["pages_below_confidence"] += sum(
                p["characters"] > 0 and p["confidence"] < ocr.MIN_CONFIDENCE
                for p in sidecar["coverage"]
            )
            summary["chunks"] += len(sidecar["chunks"])
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
