from uuid import uuid4
from app.logging_config import logger
from datetime import datetime, timezone
from app.models.document_requests import ProcessDocumentRequest
from app.services.sqs_service import send_document_processing_message
from app.services.document_store import (
    create_document_record,
    get_document_for_user_or_404,
    update_document_record,
    mark_document_processing_queued,
    mark_document_processing_enqueue_failed,
    try_start_document_processing_enqueue,
)
from app.services.file_store import save_upload_file
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from app.services.s3_service import get_object_from_s3
from app.services.s3_keys import (
    preview_image_key,
    processing_preview_image_key,
    processing_claim_preview_image_key,
)
from app.services.review_result_store import get_review_result
from app.services.s3_keys import document_prefix
from app.services.s3_service import delete_s3_prefix
from app.services.workflow_service import build_workflow_response
from app.services.document_store import try_abandon_document_processing
from app.services.document_store import request_processing_return_to_subject_details
from app.api.dependencies.auth import get_current_user
from app.services.auth_service import AuthenticatedUser

from app.services.review_asset_integrity import (
    read_review_image,
    validate_published_review_result,
)
from app.services.review_retrieval_errors import (
    REVIEW_RETRIEVAL_ERRORS,
    raise_review_retrieval_error,
)

router = APIRouter(prefix="/documents", tags=["documents"])


@router.post("/upload")
async def upload_document(
    file: UploadFile = File(...),
    document_type: Literal["nomis", "dps", "dps_multi", "unidentified"] = Form(
        ...,
        alias="documentType",
    ),
    warning_reason: (
        Literal[
            "scanned",
            "unsupported-document-type",
        ]
        | None
    ) = Form(
        None,
        alias="warningReason",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    uploaded_filename = file.filename or "document.pdf"

    if file.content_type != "application/pdf":
        logger.warning(
            "document_upload_rejected",
            extra={
                "event": "document_upload_rejected",
                "reason": "invalid_content_type",
                "content_type": file.content_type,
                "uploaded_filename": uploaded_filename,
            },
        )
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")

    document_id = str(uuid4())

    save_upload_file(
        file=file,
        document_id=document_id,
    )

    create_document_record(
        document_id=document_id,
        owner_user_id=current_user.user_id,
        filename=uploaded_filename,
        document_type=document_type,
        warning_reason=warning_reason,
    )

    logger.info(
        "document_uploaded",
        extra={
            "event": "document_uploaded",
            "document_id": document_id,
            "uploaded_filename": uploaded_filename,
            "document_type": document_type,
        },
    )

    return {
        "documentId": document_id,
        "status": "uploaded",
    }


@router.post("/{document_id}/process")
async def process_document(
    document_id: str,
    request: ProcessDocumentRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    document = get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )

    if document["status"] in {
        "enqueueing",
        "queued",
        "processing",
        "retrying",
        "ready_for_review",
    }:
        return {
            "documentId": document_id,
            "status": document["status"],
        }

    job_id = str(uuid4())

    started = try_start_document_processing_enqueue(
        document_id=document_id,
        job_id=job_id,
        subject_name=request.subjectName,
        subject_prison_number=request.subjectPrisonNumber,
        other_phrases=request.otherPhrases,
    )

    if not started:
        current_document = get_document_for_user_or_404(
            document_id,
            current_user.user_id,
        )

        return {
            "documentId": document_id,
            "status": current_document["status"],
        }

    try:
        message_id = send_document_processing_message(
            document_id=document_id,
            job_id=job_id,
        )
    except Exception:
        logger.exception(
            "document_processing_enqueue_failed",
            extra={
                "event": "document_processing_enqueue_failed",
                "document_id": document_id,
                "job_id": job_id,
            },
        )

        failed = mark_document_processing_enqueue_failed(
            document_id=document_id,
            job_id=job_id,
        )

        if not failed:
            current_document = get_document_for_user_or_404(
                document_id,
                current_user.user_id,
            )
            return {
                "documentId": document_id,
                "status": current_document["status"],
            }

        raise HTTPException(
            status_code=503,
            detail="The document could not be queued for processing",
        )

    queued = mark_document_processing_queued(
        document_id=document_id,
        job_id=job_id,
    )

    if not queued:
        current_document = get_document_for_user_or_404(
            document_id,
            current_user.user_id,
        )
        return {
            "documentId": document_id,
            "status": current_document["status"],
        }

    logger.info(
        "document_processing_queued",
        extra={
            "event": "document_processing_queued",
            "document_id": document_id,
            "job_id": job_id,
            "sqs_message_id": message_id,
        },
    )

    return {
        "documentId": document_id,
        "status": "queued",
    }


@router.get("/{document_id}/images/{image_id}.png")
async def get_document_image_preview(
    document_id: str,
    image_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    document = get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )

    try:
        result = get_review_result(document_id)

        (
            _total_pages,
            job_id,
            claim_id,
            _manifest_digest,
        ) = validate_published_review_result(
            result,
            document_id=document_id,
        )

        if job_id is None:
            key = preview_image_key(
                document_id,
                image_id,
            )

        elif claim_id is None:
            key = processing_preview_image_key(
                document_id,
                job_id,
                image_id,
            )

        else:
            key = processing_claim_preview_image_key(
                document_id,
                job_id,
                claim_id,
                image_id,
            )

        image_bytes = read_review_image(
            key,
            download=get_object_from_s3,
        )

    except REVIEW_RETRIEVAL_ERRORS as exc:
        raise_review_retrieval_error(
            exc,
            document_id=document_id,
            document_status=document.get("status"),
        )

    return Response(
        content=image_bytes,
        media_type="image/png",
        headers={
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/{document_id}/status")
async def get_document_status(
    document_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    return get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )


@router.get("/{document_id}/workflow")
async def get_document_workflow(
    document_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    document = get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )

    return build_workflow_response(document)


@router.post("/{document_id}/warning/acknowledge")
async def acknowledge_document_warning(
    document_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    document = get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )

    acknowledged_at = datetime.now(timezone.utc)

    update_document_record(
        document_id,
        warning_acknowledged_at=acknowledged_at,
    )

    document["warningAcknowledgedAt"] = acknowledged_at.isoformat()

    return build_workflow_response(document)


@router.post("/{document_id}/abandon")
async def abandon_document(
    document_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    document = get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )

    abandoned = try_abandon_document_processing(
        document_id=document_id,
    )

    if not abandoned:
        raise HTTPException(
            status_code=409,
            detail="Document can no longer be abandoned",
        )

    try:
        delete_s3_prefix(document_prefix(document_id))
    except Exception:
        logger.exception(
            "document_abandon_cleanup_failed",
            extra={
                "event": "document_abandon_cleanup_failed",
                "document_id": document_id,
            },
        )

    document["status"] = "abandoned"

    return build_workflow_response(document)



@router.post("/{document_id}/return-to-subject-details")
async def return_to_subject_details(
    document_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    # Check ownership before modifying document state.
    get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )

    result = request_processing_return_to_subject_details(
        document_id=document_id,
    )

    if result == "not_found":
        raise HTTPException(
            status_code=404,
            detail="Document not found",
        )

    if result == "conflict":
        raise HTTPException(
            status_code=409,
            detail="Document cannot return to subject details",
        )

    # Return the authoritative workflow state after the
    # transition, including cases where Review completed first.
    document = get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )

    return build_workflow_response(document)
