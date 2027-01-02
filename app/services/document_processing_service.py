from datetime import datetime, timezone
import json
import re
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from fractions import Fraction
import time
from tempfile import TemporaryDirectory
import pymupdf
import justice_redact

from app.logging_config import logger
from app.services.document_processing_failures import (
    ReviewAssetIntegrityError,
)
from app.services.review_asset_validation import (
    validate_review_chunk_pages,
    validate_generated_image_preview,
)
from justice_redact.pdf_handler.validation import (
    preflight_pdf_compatibility,
)
from app.services.document_store import (
    get_document,
    update_document_processing_progress,
)
from app.services.review_result_store import (
    publish_review_result_if_processing_owner,
)
from app.services.review_image_numbering import (
    assign_review_image_numbers,
)
from app.services.s3_keys import (
    processing_claim_geometry_chunk_key,
    processing_claim_geometry_manifest_key,
    processing_claim_review_chunk_key,
    processing_claim_review_manifest_key,
    processing_claim_review_search_chunk_key,
    processing_claim_preview_image_key,
)
from app.services.s3_service import (
    download_file_from_s3,
    upload_file_to_s3,
    upload_json_to_s3,
)
from justice_redact.detection.review import (
    detect_for_review_chunk_with_document,
    serialise_review_findings,
)
from justice_redact.detection.document_session import DocumentDetectionSession
from justice_redact.detection.runtime import build_detection_runtime
from justice_redact.pdf_handler.images import render_pdf_region_to_png

from app.services.review_asset_integrity import (
    REVIEW_INTEGRITY_VERSION,
    file_sha256,
    json_sha256,
    validate_review_manifest,
    validate_stored_review_chunk,
)


PDF_PROCESSING_CHUNK_SIZE = 100
PROCESSING_PROGRESS_SETUP_COMPLETE = 1
PROCESSING_PROGRESS_CHUNKS_COMPLETE = 98
PROCESSING_PROGRESS_ASSETS_COMPLETE = 70

_CGROUP_MEMORY_CURRENT_PATH = Path("/sys/fs/cgroup/memory.current")
_CGROUP_MEMORY_PEAK_PATH = Path("/sys/fs/cgroup/memory.peak")
_CGROUP_MEMORY_MAX_PATH = Path("/sys/fs/cgroup/memory.max")
_CGROUP_MEMORY_STAT_PATH = Path("/sys/fs/cgroup/memory.stat")
_PROC_SELF_STATUS_PATH = Path("/proc/self/status")


class DocumentProcessingCancelled(Exception):
    pass


class DocumentProcessingProgressReporter:
    def __init__(
        self,
        *,
        document_id: str,
        job_id: str,
        claim_id: str,
        initial_progress: int,
    ) -> None:
        if initial_progress < 0 or initial_progress > 99:
            raise ValueError("Initial processing progress must be between 0 and 99")

        self.document_id = document_id
        self.job_id = job_id
        self.claim_id = claim_id
        self.last_persisted_progress = initial_progress

    def report(
        self,
        progress: int,
    ) -> None:
        if progress < 0 or progress > 99:
            raise ValueError("Processing progress must be between 0 and 99")

        if progress <= self.last_persisted_progress:
            return

        updated = update_document_processing_progress(
            document_id=self.document_id,
            job_id=self.job_id,
            claim_id=self.claim_id,
            progress=progress,
        )

        if not updated:
            raise DocumentProcessingCancelled(
                "Document processing lost ownership " "while updating progress"
            )

        self.last_persisted_progress = progress


def assert_processing_active(
    is_processing_active,
) -> None:
    if not is_processing_active():
        raise DocumentProcessingCancelled(
            "Document processing is no longer authoritative"
        )


VALIDATION_OWNERSHIP_CHECK_INTERVAL_SECONDS = 2.0


def build_validation_ownership_check(
    is_processing_active,
):
    """
    Allow frequent cancellation checkpoints without
    making a database request on every inspected page.

    Authoritative ownership is still checked directly
    at processing stage boundaries and publication.
    """
    next_check_at = None

    def check():
        nonlocal next_check_at

        now = time.monotonic()

        if (
            next_check_at is not None
            and now < next_check_at
        ):
            return

        assert_processing_active(
            is_processing_active
        )

        next_check_at = (
            time.monotonic()
            + VALIDATION_OWNERSHIP_CHECK_INTERVAL_SECONDS
        )

    return check


def _log_stage(
    stage: str,
    document_id: str,
    duration_s: float,
    **extra,
) -> None:
    """
    Central helper so every pipeline stage logs the same shape.

    IMPORTANT: this function - and every logger call in this file - must
    NEVER be passed subjectName, subjectPrisonNumber, otherPhrases, extracted
    text, findings content, or other sensitive SAR data via **extra.
    """
    logger.info(
        "document_processing_stage",
        extra={
            "event": "document_processing_stage",
            "stage": stage,
            "document_id": document_id,
            "duration_ms": round(duration_s * 1000, 2),
            **extra,
        },
    )


def _read_cgroup_memory_bytes(path: Path) -> int | None:
    try:
        value = path.read_text().strip()

        if value == "max":
            return None

        return int(value)
    except (OSError, ValueError):
        return None


def _read_cgroup_memory_stat() -> dict[str, int]:
    """
    Read cgroup v2 memory.stat values.

    Values are bytes. If the file is unavailable or cannot be parsed,
    return an empty dictionary so memory instrumentation never interrupts
    document processing.
    """
    try:
        stats: dict[str, int] = {}

        for line in _CGROUP_MEMORY_STAT_PATH.read_text().splitlines():
            parts = line.split(maxsplit=1)

            if len(parts) != 2:
                continue

            key, value = parts

            try:
                stats[key] = int(value)
            except ValueError:
                continue

        return stats
    except OSError:
        return {}


def _read_process_memory_kb() -> dict[str, int]:
    """
    Read selected memory values for this worker process from /proc/self/status.

    Linux reports these fields in KiB. Missing/unparseable values are ignored.
    """
    wanted = {
        "VmRSS",
        "RssAnon",
        "RssFile",
        "RssShmem",
    }

    try:
        values: dict[str, int] = {}

        for line in _PROC_SELF_STATUS_PATH.read_text().splitlines():
            key, separator, remainder = line.partition(":")

            if not separator or key not in wanted:
                continue

            parts = remainder.strip().split()

            if not parts:
                continue

            try:
                values[key] = int(parts[0])
            except ValueError:
                continue

        return values
    except OSError:
        return {}


def _bytes_to_mb(value: int | None) -> float | None:
    if value is None:
        return None

    return round(value / (1024 * 1024), 2)


def _kb_to_mb(value: int | None) -> float | None:
    if value is None:
        return None

    return round(value / 1024, 2)


def _log_memory_snapshot(
    *,
    point: str,
    document_id: str,
    chunk_index: int,
    chunk_count: int,
    combined_findings_count: int,
    analyser_cache_size: int,
    postprocessor_cache_size: int,
) -> None:
    """
    Log non-sensitive worker/container memory diagnostics.

    cgroup values reflect the memory accounting Kubernetes uses when enforcing
    the worker memory limit. /proc/self/status values help distinguish process
    RSS from file-backed/container-level memory.

    This helper must never receive document text, findings content, subject
    details, or any other SAR data.
    """
    current_bytes = _read_cgroup_memory_bytes(
        _CGROUP_MEMORY_CURRENT_PATH,
    )
    peak_bytes = _read_cgroup_memory_bytes(
        _CGROUP_MEMORY_PEAK_PATH,
    )
    limit_bytes = _read_cgroup_memory_bytes(
        _CGROUP_MEMORY_MAX_PATH,
    )

    memory_stat = _read_cgroup_memory_stat()
    process_memory = _read_process_memory_kb()

    logger.info(
        "document_processing_memory",
        extra={
            "event": "document_processing_memory",
            "point": point,
            "document_id": document_id,
            "chunk_index": chunk_index,
            "chunk_count": chunk_count,
            "memory_current_mb": _bytes_to_mb(current_bytes),
            "memory_peak_mb": _bytes_to_mb(peak_bytes),
            "memory_limit_mb": _bytes_to_mb(limit_bytes),
            "memory_anon_mb": _bytes_to_mb(
                memory_stat.get("anon"),
            ),
            "memory_file_mb": _bytes_to_mb(
                memory_stat.get("file"),
            ),
            "memory_kernel_mb": _bytes_to_mb(
                memory_stat.get("kernel"),
            ),
            "process_rss_mb": _kb_to_mb(
                process_memory.get("VmRSS"),
            ),
            "process_rss_anon_mb": _kb_to_mb(
                process_memory.get("RssAnon"),
            ),
            "process_rss_file_mb": _kb_to_mb(
                process_memory.get("RssFile"),
            ),
            "process_rss_shmem_mb": _kb_to_mb(
                process_memory.get("RssShmem"),
            ),
            "combined_findings_count": combined_findings_count,
            "analyser_cache_size": analyser_cache_size,
            "postprocessor_cache_size": postprocessor_cache_size,
        },
    )


def get_pdf_page_count(pdf_path: Path) -> int:
    doc = pymupdf.open(str(pdf_path))

    try:
        return doc.page_count
    finally:
        doc.close()


def build_page_chunks(
    total_pages: int,
    chunk_size: int,
) -> list[dict]:
    chunks = []

    for chunk_index, page_start in enumerate(
        range(1, total_pages + 1, chunk_size),
        start=1,
    ):
        page_end = min(
            page_start + chunk_size - 1,
            total_pages,
        )

        chunks.append(
            {
                "chunkIndex": chunk_index,
                "pageStart": page_start,
                "pageEnd": page_end,
            }
        )

    return chunks


def calculate_chunk_processing_progress(
    *,
    total_pages: int,
    page_start: int,
    page_end: int,
    stage: str,
    completed: int,
    total: int,
    deferred_detection: bool = False,
) -> int:
    if total_pages <= 0:
        raise ValueError("total_pages must be greater than 0")

    if page_start < 1 or page_end < page_start or page_end > total_pages:
        raise ValueError("Invalid chunk page range")

    if total <= 0:
        raise ValueError("Progress total must be greater than 0")

    if completed < 0 or completed > total:
        raise ValueError("Progress completed must be between 0 and total")

    stage_progress = Fraction(completed, total)

    if deferred_detection:
        if stage == "extraction":
            chunk_progress = stage_progress / 2
        elif stage == "persistence":
            chunk_progress = Fraction(1, 2) + (stage_progress / 2)
        else:
            raise ValueError(f"Unknown deferred processing progress stage: {stage}")
    elif stage == "extraction":
        chunk_progress = stage_progress / 3
    elif stage == "detection":
        chunk_progress = Fraction(1, 3) + (stage_progress / 3)
    elif stage == "persistence":
        chunk_progress = Fraction(2, 3) + (stage_progress / 3)
    else:
        raise ValueError(f"Unknown processing progress stage: {stage}")

    completed_pages_before_chunk = page_start - 1
    chunk_page_count = page_end - page_start + 1

    document_work_progress = (
        Fraction(completed_pages_before_chunk, 1) + (chunk_page_count * chunk_progress)
    ) / total_pages

    end_progress = (
        PROCESSING_PROGRESS_ASSETS_COMPLETE if deferred_detection
        else PROCESSING_PROGRESS_CHUNKS_COMPLETE
    )
    progress_span = end_progress - PROCESSING_PROGRESS_SETUP_COMPLETE

    progress = PROCESSING_PROGRESS_SETUP_COMPLETE + int(
        progress_span * document_work_progress
    )

    return min(
        progress,
        end_progress,
    )


def build_review_search_pages(
    review_pages: list[dict],
) -> list[dict]:
    search_pages = []

    for page in review_pages:
        search_tables = []

        for table in page.get("tables", []):
            search_rows = []

            for row in table.get("rows", []):
                search_cells = []

                for cell in row.get("cells", []):
                    search_cells.append(
                        {
                            "cellId": cell["cellId"],
                            "tableId": (cell.get("tableId") or table["tableId"]),
                            "rowIndex": cell.get(
                                "rowIndex",
                                row.get("rowIndex", 0),
                            ),
                            "colIndex": cell.get(
                                "colIndex",
                                0,
                            ),
                            "text": cell.get(
                                "text",
                                "",
                            ),
                            "renderText": cell.get(
                                "text",
                                "",
                            ),
                            "bbox": None,
                            "isHeader": bool(
                                cell.get(
                                    "isHeader",
                                    False,
                                )
                            ),
                            "isNumeric": bool(
                                cell.get(
                                    "isNumeric",
                                    False,
                                )
                            ),
                        }
                    )

                search_rows.append(
                    {
                        "rowIndex": row.get(
                            "rowIndex",
                            0,
                        ),
                        "cells": search_cells,
                    }
                )

            search_tables.append(
                {
                    "tableId": table["tableId"],
                    "bbox": None,
                    "rows": search_rows,
                }
            )

        search_pages.append(
            {
                "pageNumber": page["pageNumber"],
                "pageId": page.get("pageId"),
                "textItems": [
                    {
                        "itemId": item["itemId"],
                        "text": item.get(
                            "text",
                            "",
                        ),
                        "renderText": item.get(
                            "text",
                            "",
                        ),
                        "bbox": None,
                    }
                    for item in page.get(
                        "textItems",
                        [],
                    )
                ],
                "tables": search_tables,
                "images": [],
            }
        )

    return search_pages


def get_justice_redact_commit_sha() -> str:
    """Return the Git commit of the installed Justice Redact package."""
    try:
        installed = distribution("justice-redact")

        imported_paths = {
            Path(path).resolve()
            for path in justice_redact.__path__
        }

        installed_path = Path(
            installed.locate_file("justice_redact")
        ).resolve()

        if imported_paths != {installed_path}:
            raise RuntimeError(
                "JUSTICE_REDACT_COMMIT_UNAVAILABLE"
            )

        raw_metadata = installed.read_text("direct_url.json")

        metadata = json.loads(raw_metadata) if raw_metadata else None

    except (PackageNotFoundError, OSError, ValueError):
        raise RuntimeError(
            "JUSTICE_REDACT_COMMIT_UNAVAILABLE"
        ) from None

    vcs_info = (
        metadata.get("vcs_info")
        if isinstance(metadata, dict)
        else None
    )

    commit_sha = (
        vcs_info.get("commit_id")
        if isinstance(vcs_info, dict)
        else None
    )

    if (
        not isinstance(vcs_info, dict)
        or vcs_info.get("vcs") != "git"
        or not isinstance(commit_sha, str)
        or not re.fullmatch(r"[0-9a-f]{40}", commit_sha)
    ):
        raise RuntimeError("JUSTICE_REDACT_COMMIT_UNAVAILABLE")

    return commit_sha


def process_document_pipeline(
    document_id: str,
    document_type: str,
    *,
    job_id: str,
    claim_id: str,
    is_processing_active=lambda: True,
) -> None:
    """
    Download and process a document in page chunks, generate review data
    and preview assets, and publish the final review result.

    Sensitive subject details must never be written to application logs.
    """
    pipeline_start = time.perf_counter()

    document = get_document(document_id)

    if not document:
        logger.warning(
            "document_processing_skipped",
            extra={
                "event": "document_processing_skipped",
                "reason": "document_not_found",
                "document_id": document_id,
            },
        )
        return

    progress_reporter = DocumentProcessingProgressReporter(
        document_id=document_id,
        job_id=job_id,
        claim_id=claim_id,
        initial_progress=document["processingProgress"],
    )

    temporary_directory = TemporaryDirectory(
        prefix="jr-processing-",
    )

    temporary_root = Path(
        temporary_directory.name
    )

    temp_pdf_path = temporary_root / "source.pdf"
    image_preview_dir = temporary_root / "images"

    check_validation_owner = (
        build_validation_ownership_check(
            is_processing_active
        )
    )

    try:
        assert_processing_active(is_processing_active)

        start = time.perf_counter()

        download_file_from_s3(
            (f"documents/{document_id}/original/" f"{document['filename']}"),
            temp_pdf_path,
        )

        _log_stage(
            "download_file_from_s3",
            document_id,
            time.perf_counter() - start,
        )

        start = time.perf_counter()

        preflight_pdf_compatibility(
            temp_pdf_path,
            check_active=check_validation_owner,
        )

        assert_processing_active(
            is_processing_active
        )

        _log_stage(
            "pdf_compatibility_preflight",
            document_id,
            time.perf_counter() - start,
        )

        page_count = get_pdf_page_count(temp_pdf_path)

        chunks = build_page_chunks(
            total_pages=page_count,
            chunk_size=PDF_PROCESSING_CHUNK_SIZE,
        )

        _log_stage(
            "chunk_plan",
            document_id,
            0,
            total_pages=page_count,
            chunk_size=PDF_PROCESSING_CHUNK_SIZE,
            chunk_count=len(chunks),
        )

        pdf_path = str(temp_pdf_path)

        other_phrases_list = [
            phrase.strip()
            for phrase in document["otherPhrases"].split(",")
            if phrase.strip()
        ]

        start = time.perf_counter()

        resolved_document_type = document["documentType"]

        if resolved_document_type == "unidentified":
            resolved_document_type = "nomis"

        justice_redact_commit_sha = get_justice_redact_commit_sha()

        detection_runtime = build_detection_runtime(
            doc_type=resolved_document_type,
            subject_name=document["subjectName"],
            subject_prison_number=document["subjectPrisonNumber"],
            extra_allow_list=other_phrases_list,
        )

        _log_stage(
            "build_detection_runtime",
            document_id,
            time.perf_counter() - start,
        )

        progress_reporter.report(
            PROCESSING_PROGRESS_SETUP_COMPLETE,
        )

        detection_session = DocumentDetectionSession(
            runtime=detection_runtime,
            total_page_count=page_count,
            max_core_pages=PDF_PROCESSING_CHUNK_SIZE,
        )
        combined_findings = []
        total_text_items = 0

        image_preview_dir.mkdir(
            parents=True,
            exist_ok=True,
        )

        preview_count = 0
        total_images = 0

        for chunk in chunks:
            assert_processing_active(is_processing_active)

            chunk_index = chunk["chunkIndex"]
            page_start = chunk["pageStart"]
            page_end = chunk["pageEnd"]

            chunk_start = time.perf_counter()

            def report_chunk_progress(
                stage: str,
                completed: int,
                total: int,
            ) -> None:
                progress = calculate_chunk_processing_progress(
                    total_pages=page_count,
                    page_start=page_start,
                    page_end=page_end,
                    stage=stage,
                    completed=completed,
                    total=total,
                    deferred_detection=True,
                )

                progress_reporter.report(progress)

            _log_memory_snapshot(
                point="before_chunk",
                document_id=document_id,
                chunk_index=chunk_index,
                chunk_count=len(chunks),
                combined_findings_count=len(combined_findings),
                analyser_cache_size=len(detection_runtime.analyser_cache),
                postprocessor_cache_size=len(detection_runtime.postprocessor_cache),
            )

            (
                chunk_result,
                chunk_document,
            ) = detect_for_review_chunk_with_document(
                pdf_path=pdf_path,
                page_start=page_start,
                page_end=page_end,
                total_page_count=page_count,
                subject_name=document["subjectName"],
                subject_prison_number=document["subjectPrisonNumber"],
                other_phrases=other_phrases_list,
                runtime=detection_runtime,
                progress_callback=report_chunk_progress,
                validate_content=True,
                check_active=check_validation_owner,
                detection_session=detection_session,
            )

            _log_memory_snapshot(
                point="after_extraction_and_context_collection",
                document_id=document_id,
                chunk_index=chunk_index,
                chunk_count=len(chunks),
                combined_findings_count=len(combined_findings),
                analyser_cache_size=len(detection_runtime.analyser_cache),
                postprocessor_cache_size=len(detection_runtime.postprocessor_cache),
            )

            assert_processing_active(is_processing_active)

            _log_stage(
                "extract_review_chunk_and_collect_context",
                document_id,
                time.perf_counter() - chunk_start,
                chunk_index=chunk_index,
                chunk_count=len(chunks),
                page_start=page_start,
                page_end=page_end,
            )

            validate_review_chunk_pages(
                chunk_result.get("pages"),
                page_start=page_start,
                page_end=page_end,
            )

            start = time.perf_counter()

            upload_json_to_s3(
                chunk_document.model_dump(),
                processing_claim_geometry_chunk_key(
                    document_id,
                    job_id,
                    claim_id,
                    chunk_index,
                ),
            )

            _log_stage(
                "upload_document_geometry_chunk",
                document_id,
                time.perf_counter() - start,
                chunk_index=chunk_index,
                chunk_count=len(chunks),
            )

            report_chunk_progress(
                "persistence",
                1,
                4,
            )

            _log_memory_snapshot(
                point="after_geometry_upload",
                document_id=document_id,
                chunk_index=chunk_index,
                chunk_count=len(chunks),
                combined_findings_count=len(combined_findings),
                analyser_cache_size=len(detection_runtime.analyser_cache),
                postprocessor_cache_size=len(detection_runtime.postprocessor_cache),
            )

            # Detection is finalized only after every audited page has supplied
            # its context. No chunk-local result may be published prematurely.
            if chunk_result.get("findings"):
                raise ReviewAssetIntegrityError("UNEXPECTED_CHUNK_LOCAL_FINDINGS")

            total_text_items += chunk_result.get(
                "summary",
                {},
            ).get(
                "totalTextItems",
                0,
            )

            start = time.perf_counter()

            # Number every extracted image before preview generation.
            # Missing image previews must not change subsequent ordinals.
            chunk["imageNumberOffset"] = total_images

            total_images = assign_review_image_numbers(
                chunk_result.get("pages", []),
                previous_count=total_images,
            )

            chunk["imageCount"] = (
                total_images - chunk["imageNumberOffset"]
            )

            for page in chunk_result.get(
                "pages",
                [],
            ):
                for image in page.get(
                    "images",
                    [],
                ):
                    check_validation_owner()

                    bbox = image["bbox"]

                    output_path = image_preview_dir / f"{image['imageId']}.png"

                    render_pdf_region_to_png(
                        pdf_path=pdf_path,
                        page_number=page["pageNumber"],
                        bbox=type(
                            "BBoxLike",
                            (),
                            {
                                "x0": bbox["x0"],
                                "y0": bbox["y0"],
                                "x1": bbox["x1"],
                                "y1": bbox["y1"],
                            },
                        )(),
                        output_path=output_path,
                    )

                    validate_generated_image_preview(
                        output_path,
                        page_number=page["pageNumber"],
                    )

                    image["previewSha256"] = file_sha256(
                        output_path
                    )

                    preview_key = processing_claim_preview_image_key(
                        document_id,
                        job_id,
                        claim_id,
                        image["imageId"],
                    )

                    upload_file_to_s3(
                        output_path,
                        preview_key,
                    )

                    preview_count += 1

                    image["imageUrl"] = (
                        f"/documents/{document_id}" f"/images/{image['imageId']}.png"
                    )

            validated_image_count = (
                validate_review_chunk_pages(
                    chunk_result.get("pages"),
                    page_start=page_start,
                    page_end=page_end,
                    document_id=document_id,
                )
            )

            if validated_image_count != chunk["imageCount"]:
                raise ReviewAssetIntegrityError(
                    "REVIEW_IMAGE_COUNT_MISMATCH"
                )

            _log_stage(
                "preview_generation_and_upload_chunk",
                document_id,
                time.perf_counter() - start,
                chunk_index=chunk_index,
                chunk_count=len(chunks),
            )

            report_chunk_progress(
                "persistence",
                2,
                4,
            )

            review_chunk = {
                "chunkIndex": chunk_index,
                "pageStart": page_start,
                "pageEnd": page_end,
                "pages": chunk_result.get(
                    "pages",
                    [],
                ),
            }

            start = time.perf_counter()

            chunk["reviewSha256"] = json_sha256(
                review_chunk
            )

            validate_stored_review_chunk(
                review_chunk,
                chunk,
                document_id=document_id,
            )

            upload_json_to_s3(
                review_chunk,
                processing_claim_review_chunk_key(
                    document_id,
                    job_id,
                    claim_id,
                    chunk_index,
                ),
            )

            _log_stage(
                "upload_document_review_chunk",
                document_id,
                time.perf_counter() - start,
                chunk_index=chunk_index,
                chunk_count=len(chunks),
                page_start=page_start,
                page_end=page_end,
            )

            report_chunk_progress(
                "persistence",
                3,
                4,
            )

            search_pages = build_review_search_pages(
                chunk_result.get(
                    "pages",
                    [],
                )
            )

            search_chunk = {
                "chunkIndex": chunk_index,
                "pageStart": page_start,
                "pageEnd": page_end,
                "pages": search_pages,
            }

            start = time.perf_counter()

            chunk["searchSha256"] = json_sha256(
                search_chunk
            )

            validate_stored_review_chunk(
                search_chunk,
                chunk,
                document_id=document_id,
                search=True,
            )

            upload_json_to_s3(
                search_chunk,
                processing_claim_review_search_chunk_key(
                    document_id,
                    job_id,
                    claim_id,
                    chunk_index,
                ),
            )

            _log_stage(
                "upload_document_review_search_chunk",
                document_id,
                time.perf_counter() - start,
                chunk_index=chunk_index,
                chunk_count=len(chunks),
                page_start=page_start,
                page_end=page_end,
            )

            report_chunk_progress(
                "persistence",
                4,
                4,
            )

            _log_memory_snapshot(
                point="before_cleanup",
                document_id=document_id,
                chunk_index=chunk_index,
                chunk_count=len(chunks),
                combined_findings_count=len(combined_findings),
                analyser_cache_size=len(detection_runtime.analyser_cache),
                postprocessor_cache_size=len(detection_runtime.postprocessor_cache),
            )

            del review_chunk
            del search_chunk
            del search_pages
            del chunk_result
            del chunk_document

            _log_memory_snapshot(
                point="after_cleanup",
                document_id=document_id,
                chunk_index=chunk_index,
                chunk_count=len(chunks),
                combined_findings_count=len(combined_findings),
                analyser_cache_size=len(detection_runtime.analyser_cache),
                postprocessor_cache_size=len(detection_runtime.postprocessor_cache),
            )

        if preview_count != total_images:
            raise ReviewAssetIntegrityError(
                "REVIEW_PREVIEW_COUNT_MISMATCH"
            )

        assert_processing_active(
            is_processing_active
        )

        def report_detection_progress(completed: int, total: int) -> None:
            progress_reporter.report(
                PROCESSING_PROGRESS_ASSETS_COMPLETE
                + (PROCESSING_PROGRESS_CHUNKS_COMPLETE - PROCESSING_PROGRESS_ASSETS_COMPLETE)
                * completed // total
            )

        processing_snapshot = detection_session.processing_snapshot()

        page_text = processing_snapshot["page_text"]

        model_configuration = {
            **processing_snapshot["model_configuration"],
            "document_type": document["documentType"],
            "effective_document_type": resolved_document_type,
        }

        detection_started = time.perf_counter()
        combined_findings = serialise_review_findings(
            detection_session.finalize(
                progress_callback=report_detection_progress,
                check_active=check_validation_owner,
            )
        )
        assert_processing_active(is_processing_active)
        progress_reporter.report(PROCESSING_PROGRESS_CHUNKS_COMPLETE)
        _log_stage(
            "detect_full_document_context",
            document_id,
            time.perf_counter() - detection_started,
            total_findings=len(combined_findings),
        )

        manifest = {
            "chunkSize": PDF_PROCESSING_CHUNK_SIZE,
            "totalPages": page_count,
            "totalImages": total_images,
            "chunks": [
                {
                    key: value
                    for key, value in chunk.items()
                    if key not in {
                        "reviewSha256",
                        "searchSha256",
                    }
                }
                for chunk in chunks
            ],
        }

        review_manifest = {
            **manifest,
            "integrityVersion": REVIEW_INTEGRITY_VERSION,
            "chunks": chunks,
        }

        review_manifest_sha256 = json_sha256(
            review_manifest
        )

        validate_review_manifest(
            review_manifest,
            total_pages=page_count,
            expected_sha256=review_manifest_sha256,
        )

        start = time.perf_counter()

        upload_json_to_s3(
            manifest,
            processing_claim_geometry_manifest_key(document_id, job_id, claim_id),
        )

        _log_stage(
            "upload_document_geometry_manifest",
            document_id,
            time.perf_counter() - start,
        )

        start = time.perf_counter()

        upload_json_to_s3(
            review_manifest,
            processing_claim_review_manifest_key(document_id, job_id, claim_id),
        )

        _log_stage(
            "upload_document_review_manifest",
            document_id,
            time.perf_counter() - start,
        )

        result = {
            "summary": {
                "totalPages": page_count,
                "totalTextItems": total_text_items,
                "totalFindings": len(combined_findings),
                "totalImages": total_images,
            },
            "subjectDetails": {
                "subjectName": (document["subjectName"] or ""),
                "subjectPrisonNumber": (document["subjectPrisonNumber"] or ""),
                "otherPhrases": other_phrases_list,
            },
            "pages": [],
            "findings": combined_findings,
            "documentId": document_id,
            "filename": document["filename"],
            "status": "ready_for_review",
            "processingAssets": {
                "layout": "claim",
                "jobId": job_id,
                "claimId": claim_id,
                "reviewIntegrityVersion": REVIEW_INTEGRITY_VERSION,
                "reviewManifestSha256": review_manifest_sha256,
            },
        }

        assert_processing_active(is_processing_active)

        progress_reporter.report(99)

        review_json_bytes = len(
            json.dumps(
                result,
                separators=(",", ":"),
            ).encode("utf-8")
        )

        logger.info(
            "document_processing_review_result_size",
            extra={
                "event": ("document_processing_" "review_result_size"),
                "document_id": document_id,
                "total_pages": page_count,
                "total_findings": len(combined_findings),
                "review_json_bytes": review_json_bytes,
                "review_json_mb": round(
                    review_json_bytes / (1024 * 1024),
                    2,
                ),
            },
        )

        start = time.perf_counter()

        published = publish_review_result_if_processing_owner(
            document_id=document_id,
            job_id=job_id,
            claim_id=claim_id,
            review_json=result,
            page_text=page_text,
            justice_redact_commit_sha=justice_redact_commit_sha,
            model_configuration=model_configuration,
            completed_at=datetime.now(timezone.utc),
        )

        if not published:
            raise DocumentProcessingCancelled(
                "Document processing lost ownership " "before final publication"
            )

        _log_stage(
            "upsert_review_result",
            document_id,
            time.perf_counter() - start,
        )

        logger.info(
            "document_processing_completed",
            extra={
                "event": "document_processing_completed",
                "document_id": document_id,
                "total_pages": page_count,
                "total_text_items": total_text_items,
                "total_findings": len(combined_findings),
                "preview_count": preview_count,
                "duration_ms": round(
                    (time.perf_counter() - pipeline_start) * 1000,
                    2,
                ),
            },
        )

    except Exception as exc:

        original_error = getattr(
            exc,
            "orig",
            None,
        )

        logger.error(
            "document_processing_attempt_failed",
            extra={
                "event": ("document_processing_" "attempt_failed"),
                "document_id": document_id,
                "error_type": type(exc).__name__,
                "db_error_type": (
                    type(original_error).__name__
                    if original_error is not None
                    else None
                ),
                "sqlstate": getattr(
                    original_error,
                    "sqlstate",
                    None,
                ),
                "connection_invalidated": getattr(
                    exc,
                    "connection_invalidated",
                    None,
                ),
                "duration_ms": round(
                    (time.perf_counter() - pipeline_start) * 1000,
                    2,
                ),
            },
        )

        raise

    finally:
        try:
            temporary_directory.cleanup()

        except OSError as exc:
            logger.error(
                "document_processing_temporary_cleanup_failed",
                extra={
                    "event": (
                        "document_processing_temporary_cleanup_failed"
                    ),
                    "document_id": document_id,
                    "error_type": type(exc).__name__,
                },
            )
