"""Translate Review retrieval failures into safe API responses."""

from fastapi import HTTPException

from app.logging_config import logger
from app.services.document_processing_failures import (
    REVIEW_CONTENT_INCOMPLETE,
    ReviewAssetIntegrityError,
)
from app.services.review_asset_integrity import (
    ReviewAssetUnavailableError,
    ReviewPageRangeError,
    ReviewResultMissingError,
)


REVIEW_RETRIEVAL_ERRORS = (
    ReviewAssetIntegrityError,
    ReviewAssetUnavailableError,
    ReviewPageRangeError,
    ReviewResultMissingError,
)


_PUBLISHED_DOCUMENT_STATUSES = frozenset({
    "ready_for_review",
    "reviewing",
    "review_complete",
    "applying_redactions",
    "export_ready",
    "redacted",
    "redaction_complete",
    "redaction_failed",
})


def raise_review_retrieval_error(
    exc: Exception,
    *,
    document_id: str,
    document_status: str | None,
) -> None:
    if isinstance(exc, ReviewPageRangeError):
        raise HTTPException(
            status_code=400,
            detail="Invalid Review page range",
        ) from None

    if isinstance(exc, ReviewAssetUnavailableError):
        logger.warning(
            "review_storage_unavailable",
            extra={
                "event": "review_storage_unavailable",
                "document_id": document_id,
            },
        )

        raise HTTPException(
            status_code=503,
            detail="Review data is temporarily unavailable",
        ) from None

    if isinstance(exc, ReviewResultMissingError):
        if document_status not in _PUBLISHED_DOCUMENT_STATUSES:
            raise HTTPException(
                status_code=404,
                detail="Processed review data not found",
            ) from None

        reason = "PUBLISHED_REVIEW_RESULT_MISSING"
        page_number = None

    elif isinstance(exc, ReviewAssetIntegrityError):
        reason = exc.reason
        page_number = exc.page_number

    else:
        raise exc

    logger.error(
        "review_content_integrity_failed",
        extra={
            "event": "review_content_integrity_failed",
            "document_id": document_id,
            "reason": reason,
            "page_number": page_number,
        },
    )

    raise HTTPException(
        status_code=409,
        detail={
            "code": REVIEW_CONTENT_INCOMPLETE,
            "message": "Review content is incomplete or invalid",
        },
    ) from None
