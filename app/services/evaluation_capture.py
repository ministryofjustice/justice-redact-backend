"""Capture evaluation inputs from the processing worker, never from AP S3."""
from dataclasses import asdict
from datetime import datetime, timezone
from importlib.metadata import distribution
import json
from pathlib import Path
import re

import pymupdf
import justice_redact
from sqlalchemy import delete, func, insert, literal, or_, select

from app.core.database import SessionLocal
from app.models.document import Document
from app.models.processing_result import (
    ProcessingPage, ProcessingPageStaging, ProcessingResult,
)
from justice_redact.pdf_handler.aggregation.build_payloads import build_page_payload
from justice_redact.pdf_handler.review_sources import iter_review_text_sources
from justice_redact.pdf_handler.sections.nomis_modules import detect_nomis_module_for_page
from justice_redact.presidio_settings.analysers import (
    COMPREHEND_CHUNK_OVERLAP_CHARS, COMPREHEND_SAFE_TEXT_BYTES,
    COMPREHEND_SPLIT_LOOKBACK_CHARS,
)


def installed_model_commit() -> str:
    """Use the installed dependency provenance, not the backend image tag."""
    try:
        installed = distribution("justice-redact")
        # Refuse a PYTHONPATH override or editable checkout whose source might
        # differ from the installed immutable dependency.
        if {Path(path).resolve() for path in justice_redact.__path__} != {
            Path(installed.locate_file("justice_redact")).resolve()
        }:
            raise ValueError("unverified import location")
        metadata = json.loads(installed.read_text("direct_url.json") or "{}")
        vcs = metadata.get("vcs_info", {})
        sha = vcs.get("commit_id", "")
        if vcs.get("vcs") == "git" and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
            return sha
    except (ValueError, TypeError, AttributeError, OSError):
        pass
    raise RuntimeError("JUSTICE_REDACT_COMMIT_PROVENANCE_UNAVAILABLE")


def capture_model_configuration(runtime, detection_session) -> dict:
    settings = runtime.settings
    labels = sorted({"full_document", "unknown_module", "__document_defaults__", *settings.section_overrides})
    policies = {}
    for label in labels:
        policy = settings.policy_for(label)
        policies[label] = {
            "presidio_entities": policy.presidio_entities,
            "comprehend_entities": policy.comprehend_entities,
            "score_threshold": policy.score_threshold,
            "analyser_allow_list": [*policy.allow_list, *runtime.subject_allow_list],
            "postprocessor_allow_list": settings.resolved_allow_list(label, runtime.context),
        }
    return {
        "configuration_schema_version": 1,
        "document_settings": {
            **settings.summary(),
            "presidio_model_config": settings.presidio_model_config,
            "base_allow_list": settings.allow_list,
        },
        "runtime_context": asdict(runtime.context),
        "subject_allow_list": runtime.subject_allow_list,
        "resolved_section_policies": policies,
        "unlisted_section_policy": "__document_defaults__",
        "detection": {
            "max_core_pages": detection_session.max_core_pages,
            "max_core_chars": detection_session.max_core_chars,
            "context_chars": detection_session.context_chars,
            "section_grouping": "contiguous_nomis_modules_or_full_document",
            "language": "en",
            "comprehend_safe_text_bytes": COMPREHEND_SAFE_TEXT_BYTES,
            "comprehend_chunk_overlap_chars": COMPREHEND_CHUNK_OVERLAP_CHARS,
            "comprehend_split_lookback_chars": COMPREHEND_SPLIT_LOOKBACK_CHARS,
        },
        "page_text_extraction": {"library": "pymupdf", "mode": "text", "sort": True},
        "offset_convention": "zero-based Unicode code points, end exclusive",
    }


def capture_page_inputs(pdf_path, chunk_document, effective_document_type: str, check_active) -> list[dict]:
    rows = []
    with pymupdf.open(pdf_path) as pdf:
        for page in chunk_document.pages:
            check_active()
            payload = build_page_payload(page)
            spans = iter(payload.spans)
            items = []
            seen_sources = set()
            next_offset = 0
            have_text = False
            for order, (source, table_id) in enumerate(iter_review_text_sources(page)):
                text = source.text or ""
                item = {
                    "source_index": order,
                    "source_type": "text_item" if table_id is None else "table_cell",
                    "text": text,
                    "detector_start": None,
                    "detector_end": None,
                }
                if table_id is None:
                    item.update(item_id=source.item_id, reading_order=source.reading_order)
                else:
                    item.update(
                        table_id=table_id, cell_id=source.cell_id,
                        row_index=source.row_index, column_index=source.col_index,
                    )
                identity = (item.get("item_id"), item.get("table_id"), item.get("cell_id"))
                if identity in seen_sources:
                    raise ValueError("EVALUATION_DUPLICATE_SOURCE")
                seen_sources.add(identity)
                if text.strip():
                    next_offset += int(have_text)
                    span = next(spans, None)
                    if (
                        span is None or span.page_number != page.page_number
                        or span.source_type != item["source_type"]
                        or span.item_id != item.get("item_id")
                        or span.table_id != item.get("table_id")
                        or span.cell_id != item.get("cell_id")
                        or span.local_start != 0 or span.local_end != len(text)
                        or span.start != next_offset or span.end != next_offset + len(text)
                        or payload.text[span.start:span.end] != text
                    ):
                        raise ValueError("EVALUATION_SOURCE_MAPPING_MISMATCH")
                    item.update(detector_start=span.start, detector_end=span.end)
                    next_offset = span.end
                    have_text = True
                items.append(item)
            if next(spans, None) is not None or next_offset != len(payload.text):
                raise ValueError("EVALUATION_SOURCE_MAPPING_MISMATCH")
            rows.append({
                "page_number": page.page_number,
                "page_text": pdf[page.page_number - 1].get_text("text", sort=True),
                "detector_page_text": payload.text,
                "source_items": items,
                "page_metadata": {
                    "page_id": page.page_id, "width": page.width, "height": page.height,
                    "coordinate_space": "extracted PDF page coordinates",
                    "images": [
                        {"image_id": image.image_id, "index_on_page": i,
                         "bbox": image.bbox.model_dump()}
                        for i, image in enumerate(page.images, start=1)
                    ],
                    "image_records": [
                        {"image_record_id": record.image_record_id, "record_id": record.record_id,
                         "image_id": record.image_id, "text_item_ids": record.text_item_ids,
                         "bbox": record.bbox.model_dump()}
                        for record in page.image_records
                    ],
                },
                "nomis_module_label": (
                    detect_nomis_module_for_page(page) if effective_document_type == "nomis" else None
                ),
            })
    return rows


def stage_processing_pages(document_id, job_id, claim_id, rows) -> bool:
    """Reject stale claims and keep transactions bounded to a PDF chunk."""
    with SessionLocal() as session:
        owner = session.execute(
            select(Document.document_id)
            .where(
                Document.document_id == document_id,
                Document.status == "processing",
                Document.processing_job_id == job_id,
                Document.processing_claim_id == claim_id,
            ).with_for_update()
        ).scalar_one_or_none()
        if owner is None:
            return False
        staging = ProcessingPageStaging
        session.execute(delete(staging).where(
            staging.document_id == document_id,
            or_(staging.processing_job_id != job_id, staging.claim_id != claim_id),
        ))
        now = datetime.now(timezone.utc)
        session.execute(insert(staging), [
            {**row, "document_id": document_id, "processing_job_id": job_id,
             "claim_id": claim_id, "staged_at": now}
            for row in rows
        ])
        session.commit()
        return True


def discard_processing_staging(document_id, job_id, claim_id) -> None:
    staging = ProcessingPageStaging
    with SessionLocal() as session:
        session.execute(delete(staging).where(
            staging.document_id == document_id,
            staging.processing_job_id == job_id, staging.claim_id == claim_id,
        ))
        session.commit()


def promote_processing_result(session, document, job_id, claim_id, review_json,
                              completed_at, provenance) -> None:
    """Called inside the owner-locked review publication transaction."""
    staging = ProcessingPageStaging
    selected = (
        staging.document_id == document.document_id,
        staging.processing_job_id == job_id,
        staging.claim_id == claim_id,
    )
    summary = review_json["summary"]
    total_pages = summary["totalPages"]
    count, first, last = session.execute(select(
        func.count(), func.min(staging.page_number), func.max(staging.page_number)
    ).where(*selected)).one()
    if total_pages <= 0 or (count, first, last) != (total_pages, 1, total_pages):
        raise ValueError("EVALUATION_PAGE_SEQUENCE_INCOMPLETE")
    if document.document_type != provenance["document_type"]:
        raise ValueError("EVALUATION_DOCUMENT_TYPE_CHANGED")
    findings = review_json["findings"]
    if summary["totalFindings"] != len(findings):
        raise ValueError("EVALUATION_FINDINGS_COUNT_MISMATCH")
    subject = review_json["subjectDetails"]
    session.add(ProcessingResult(
        processing_result_id=job_id, document_id=document.document_id,
        published_claim_id=claim_id, filename=document.filename,
        document_type=provenance["document_type"],
        effective_document_type=provenance["effective_document_type"],
        justice_redact_commit_sha=provenance["justice_redact_commit_sha"],
        processed_at=completed_at,
        processing_started_at=document.processing_started_at,
        processing_attempt_count=document.processing_attempt_count,
        subject_name=subject["subjectName"],
        subject_prison_number=subject["subjectPrisonNumber"],
        other_phrases=subject["otherPhrases"],
        total_pages=total_pages, total_text_items=summary["totalTextItems"],
        total_findings=len(findings), total_images=provenance["total_images"],
        model_configuration=provenance["model_configuration"],
        ai_findings=findings,
    ))
    session.flush()
    session.execute(insert(ProcessingPage).from_select(
        ["processing_result_id", "page_number", "page_text", "source_items",
         "detector_page_text", "nomis_module_label", "page_metadata"],
        select(literal(job_id), staging.page_number, staging.page_text, staging.source_items,
               staging.detector_page_text, staging.nomis_module_label, staging.page_metadata).where(*selected),
    ))
    session.execute(delete(staging).where(*selected))
