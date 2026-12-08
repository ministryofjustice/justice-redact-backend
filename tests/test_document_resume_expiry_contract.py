from datetime import datetime, timedelta, timezone

import pytest

from app.models.document import Document
from app.services.document_store import (
    document_to_dict,
    get_document_resume_expiry,
)
from app.services.workflow_service import build_workflow_response


@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        (
            datetime(2026, 12, 8, 13, 30, tzinfo=timezone.utc),
            datetime(2027, 1, 7, 13, 30, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 12, 8, 13, 30),
            datetime(2027, 1, 7, 13, 30, tzinfo=timezone.utc),
        ),
        (
            datetime(
                2026,
                12,
                8,
                14,
                30,
                tzinfo=timezone(timedelta(hours=1)),
            ),
            datetime(2027, 1, 7, 13, 30, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc),
            datetime(2026, 4, 14, 12, 0, tzinfo=timezone.utc),
        ),
    ],
)
def test_document_resume_expiry_is_30_days_after_creation(
    created_at,
    expected,
):
    assert get_document_resume_expiry(created_at) == expected


def test_document_representation_exposes_resume_expiry():
    document = Document(
        document_id="document-1",
        filename="example.pdf",
        status="ready_for_review",
        created_at=datetime(
            2026, 12, 8, 13, 30, tzinfo=timezone.utc
        ),
    )

    result = document_to_dict(document)

    assert result["resumeExpiresAt"] == (
        "2027-01-07T13:30:00+00:00"
    )


def test_review_workflow_exposes_authoritative_resume_expiry():
    document = Document(
        document_id="document-1",
        filename="example.pdf",
        status="ready_for_review",
        created_at=datetime(
            2026, 12, 8, 13, 30, tzinfo=timezone.utc
        ),
    )

    document_data = document_to_dict(document)
    workflow = build_workflow_response(document_data)

    assert workflow["documentId"] == "document-1"
    assert workflow["preferredPage"] == "review"
    assert workflow["allowedPages"] == ["review"]

    assert workflow["resumeExpiresAt"] == (
        document_data["resumeExpiresAt"]
    )

    assert workflow["resumeExpiresAt"] == (
        "2027-01-07T13:30:00+00:00"
    )


def test_workflow_preserves_existing_partial_document_contract():
    workflow = build_workflow_response(
        {
            "documentId": "document-1",
            "status": "ready_for_review",
            "currentRedactionRunId": None,
        }
    )

    assert workflow == {
        "documentId": "document-1",
        "status": "ready_for_review",
        "currentRedactionRunId": None,
        "preferredPage": "review",
        "allowedPages": ["review"],
    }
