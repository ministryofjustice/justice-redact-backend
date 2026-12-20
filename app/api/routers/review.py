from fastapi import APIRouter, Depends, HTTPException, Query

from app.services.document_store import (
    get_document_for_user_or_404,
)
from app.services.review_asset_integrity import (
    validate_published_review_result,
)
from app.services.review_data_service import (
    get_review_pages,
    get_review_search_pages,
)
from app.services.review_result_store import (
    get_review_result,
)
from app.services.review_retrieval_errors import (
    REVIEW_RETRIEVAL_ERRORS,
    raise_review_retrieval_error,
)
from app.api.dependencies.auth import get_current_user
from app.services.auth_service import AuthenticatedUser


router = APIRouter(
    prefix="/documents",
    tags=["review"],
)

MAX_REVIEW_PAGE_RANGE = 50


@router.get("/{document_id}/review")
async def get_document_review(
    document_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    document = get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )

    try:
        result = get_review_result(document_id)

        validate_published_review_result(
            result,
            document_id=document_id,
        )

        return result

    except REVIEW_RETRIEVAL_ERRORS as exc:
        raise_review_retrieval_error(
            exc,
            document_id=document_id,
            document_status=document.get("status"),
        )


@router.get("/{document_id}/review/pages")
async def get_document_review_pages(
    document_id: str,
    page_start: int = Query(
        ...,
        alias="pageStart",
        ge=1,
    ),
    page_end: int = Query(
        ...,
        alias="pageEnd",
        ge=1,
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    document = get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )

    if page_end < page_start:
        raise HTTPException(
            status_code=400,
            detail="pageEnd must be greater than or equal to pageStart",
        )

    requested_page_count = page_end - page_start + 1

    if requested_page_count > MAX_REVIEW_PAGE_RANGE:
        raise HTTPException(
            status_code=400,
            detail=(
                f"A maximum of "
                f"{MAX_REVIEW_PAGE_RANGE} pages "
                f"can be requested at once"
            ),
        )

    try:
        pages = get_review_pages(
            document_id=document_id,
            page_start=page_start,
            page_end=page_end,
        )

    except REVIEW_RETRIEVAL_ERRORS as exc:
        raise_review_retrieval_error(
            exc,
            document_id=document_id,
            document_status=document.get("status"),
        )

    return {
        "pageStart": page_start,
        "pageEnd": page_end,
        "pages": pages,
    }


@router.get("/{document_id}/review/search")
async def get_document_review_search(
    document_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    document = get_document_for_user_or_404(
        document_id,
        current_user.user_id,
    )

    try:
        pages = get_review_search_pages(
            document_id=document_id,
        )

    except REVIEW_RETRIEVAL_ERRORS as exc:
        raise_review_retrieval_error(
            exc,
            document_id=document_id,
            document_status=document.get("status"),
        )

    return {"pages": pages}
