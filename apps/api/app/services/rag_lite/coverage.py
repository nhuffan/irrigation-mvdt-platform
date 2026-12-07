"""Live read-only coverage, using the same scope and integrity gates as retrieval."""

from app.schemas.rag_lite import RagCoverage, RagCoverageDiagnostics
from app.services.rag_lite import ocr
from app.services.rag_lite.indexer import inspect_document, load_allowlist
from app.services.rag_lite.retriever import (
    EvidenceSelection,
    documents_for_reservoir,
    reviewed_records,
)
from app.services.rag_lite.sections import scoped_chunks


def search_coverage(
    db,
    storage,
    settings,
    reservoir_id,
    asset_id=None,
    *,
    selection: EvidenceSelection | None = None,
):
    result = RagCoverage()
    records = (
        [
            r
            for r in reviewed_records(db, asset_id, selection)
            if r.source.reservoir_id == reservoir_id
        ]
        if asset_id
        else []
    )
    source_ids = {r.source_id for r in records}
    docs = [
        d
        for d in documents_for_reservoir(db, reservoir_id, selection)
        if not asset_id or d.source_id in source_ids
    ]
    reasons = []
    diag = (
        RagCoverageDiagnostics(
            asset_id=asset_id,
            reviewed_attributes=len(records),
            direct_documents=len(docs),
        )
        if asset_id
        else None
    )
    if diag:
        if not records:
            reasons.append("NO_REVIEWED_ATTRIBUTE")
        if not docs:
            reasons.append("NO_DIRECT_DOCUMENT")
        sources = {r.source_id: r.source for r in records}
        sources.update({d.source_id: d.source for d in docs})
        diag.unknown_metadata_sources = sum(
            not s.source_date
            or not s.authority_level
            or s.authority_level == "UNKNOWN"
            or not s.title
            or not s.source_code
            for s in sources.values()
        )
        if diag.unknown_metadata_sources:
            reasons.append("SOURCE_METADATA_UNKNOWN")
    allowlist = load_allowlist(settings.rag_lite_allowlist_path)
    counters = {
        "NOT_AUTHORIZED": "not_authorized_documents",
        "DOCUMENT_MISSING": "missing_documents",
        "DOCUMENT_INVALID": "invalid_documents",
        "INDEX_INVALID": "invalid_indexes",
        "EXTRACTION_LIMITED": "extraction_limited_documents",
    }
    for doc in docs:
        index, issues = inspect_document(storage, settings, doc, allowlist)
        extra, issues, _ = ocr.apply(settings, doc, index, issues)
        reasons.extend(issues)
        if diag:
            for code in issues:
                if code in counters:
                    setattr(diag, counters[code], getattr(diag, counters[code]) + 1)
        if "NOT_AUTHORIZED" in issues:
            continue
        result.authorized_documents += 1
        chunks = scoped_chunks(index, asset_id) + extra if index else []
        if extra:
            result.ocr_documents = (result.ocr_documents or 0) + 1
            result.ocr_pages = (result.ocr_pages or 0) + len({c["page"] for c in extra})
        if chunks:
            result.searchable_documents += 1
            result.searchable_pages += len({c["page"] for c in chunks})
            result.indexed_chunks += len(chunks)
        elif asset_id and index and index["chunks"]:
            # The authorized original and its index are usable, but the shared
            # source has no reviewed passage for this exact asset/component.
            reasons.append("NO_SCOPED_PASSAGE")
            diag.unscoped_documents += 1
        elif "IMAGE_ONLY" in issues:
            result.image_only_documents += 1
        else:
            result.unavailable_documents += 1
    if diag:
        diag.reason_codes = list(dict.fromkeys(reasons))
        result.diagnostics = diag
    return result
