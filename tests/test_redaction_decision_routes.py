import pytest
from fastapi import HTTPException

from app.api.routers import redactions
from app.models.redaction_models import (
    ApplyRedactionsRequest,
    SaveRedactionDecisionsRequest,
)
from app.services.auth_service import AuthenticatedUser


CURRENT_USER = AuthenticatedUser(
    user_id="user-123",
    email="user@justice.gov.uk",
)


@pytest.mark.anyio
async def test_get_redaction_decisions_returns_revision_state(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {"documentId": document_id},
    )

    monkeypatch.setattr(
        redactions,
        "get_redaction_decision_state",
        lambda document_id: {
            "documentId": document_id,
            "revision": 4,
            "decisions": [],
            "updatedAt": "2026-08-19T12:00:00+00:00",
        },
        raising=False,
    )

    response = await redactions.get_document_redaction_decisions(
        "document-123",
        current_user=CURRENT_USER,
    )

    assert response == {
        "documentId": "document-123",
        "revision": 4,
        "decisions": [],
        "updatedAt": "2026-08-19T12:00:00+00:00",
    }


@pytest.mark.anyio
async def test_save_redaction_decisions_returns_new_revision(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {"documentId": document_id},
    )

    monkeypatch.setattr(
        redactions,
        "save_redaction_decisions",
        lambda **kwargs: {
            "saved": True,
            "revision": 5,
        },
        raising=False,
    )

    request = SaveRedactionDecisionsRequest(
        documentId="document-123",
        decisions=[],
        expectedRevision=4,
    )

    response = await redactions.save_document_redaction_decisions(
        "document-123",
        request,
        current_user=CURRENT_USER,
    )

    assert response == {
        "documentId": "document-123",
        "status": "saved",
        "revision": 5,
    }


@pytest.mark.anyio
async def test_save_redaction_decisions_rejects_stale_revision(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {"documentId": document_id},
    )

    monkeypatch.setattr(
        redactions,
        "save_redaction_decisions",
        lambda **kwargs: {
            "saved": False,
            "revision": 5,
        },
        raising=False,
    )

    request = SaveRedactionDecisionsRequest(
        documentId="document-123",
        decisions=[],
        expectedRevision=4,
    )

    with pytest.raises(HTTPException) as exc_info:
        await redactions.save_document_redaction_decisions(
            "document-123",
            request,
            current_user=CURRENT_USER,
        )

    assert exc_info.value.status_code == 409


@pytest.mark.anyio
async def test_apply_redactions_queues_redaction_run(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {
            "documentId": document_id,
        },
    )

    captured = {}

    def fake_create_redaction_run(**kwargs):
        captured.update(kwargs)

        return {
            "created": True,
            "runId": kwargs["run_id"],
            "reviewRevision": kwargs["expected_review_revision"],
        }

    monkeypatch.setattr(
        redactions,
        "create_redaction_run",
        fake_create_redaction_run,
    )

    monkeypatch.setattr(
        redactions,
        "send_redaction_processing_message",
        lambda **kwargs: "message-123",
    )

    monkeypatch.setattr(
        redactions,
        "mark_redaction_run_queued",
        lambda **kwargs: True,
    )

    request = ApplyRedactionsRequest(
        documentId="document-123",
        decisions=[
            {
                "kind": "text",
                "offsetEncoding": "utf16-v1",
                "pageNumber": 1,
                "itemId": "item-1",
                "start": 0,
                "end": 5,
                "text": "hello",
                "source": "manual",
                "action": "redact",
            }
        ],
        expectedRevision=4,
    )

    response = await redactions.apply_redactions(
        document_id="document-123",
        request=request,
        current_user=CURRENT_USER,
    )

    assert response["documentId"] == "document-123"
    assert response["status"] == "queued"
    assert response["runId"] == captured["run_id"]

    assert captured["document_id"] == "document-123"
    assert captured["expected_review_revision"] == 4


@pytest.mark.anyio
async def test_apply_redactions_returns_503_when_sqs_enqueue_fails(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {
            "documentId": document_id,
        },
    )

    monkeypatch.setattr(
        redactions,
        "create_redaction_run",
        lambda **kwargs: {
            "created": True,
            "runId": kwargs["run_id"],
            "reviewRevision": kwargs["expected_review_revision"],
        },
    )

    def fail_send(**kwargs):
        raise RuntimeError("SQS unavailable")

    monkeypatch.setattr(
        redactions,
        "send_redaction_processing_message",
        fail_send,
    )

    failed_runs = []

    monkeypatch.setattr(
        redactions,
        "fail_redaction_run_enqueue",
        lambda **kwargs: failed_runs.append(kwargs) or True,
    )

    request = ApplyRedactionsRequest(
        documentId="document-123",
        decisions=[
            {
                "kind": "text",
                "offsetEncoding": "utf16-v1",
                "pageNumber": 1,
                "itemId": "item-1",
                "start": 0,
                "end": 5,
                "text": "hello",
                "source": "manual",
                "action": "redact",
            }
        ],
        expectedRevision=4,
    )

    with pytest.raises(HTTPException) as exc_info:
        await redactions.apply_redactions(
            document_id="document-123",
            request=request,
            current_user=CURRENT_USER,
        )

    assert exc_info.value.status_code == 503
    assert len(failed_runs) == 1
    assert failed_runs[0]["error_message"] == ("The redaction run could not be queued")


@pytest.mark.anyio
async def test_apply_redactions_returns_409_when_run_is_superseded_during_enqueue(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {
            "documentId": document_id,
        },
    )

    monkeypatch.setattr(
        redactions,
        "create_redaction_run",
        lambda **kwargs: {
            "created": True,
            "runId": kwargs["run_id"],
            "reviewRevision": kwargs["expected_review_revision"],
        },
    )

    monkeypatch.setattr(
        redactions,
        "send_redaction_processing_message",
        lambda **kwargs: "message-123",
    )

    monkeypatch.setattr(
        redactions,
        "mark_redaction_run_queued",
        lambda **kwargs: False,
    )

    request = ApplyRedactionsRequest(
        documentId="document-123",
        decisions=[
            {
                "kind": "text",
                "offsetEncoding": "utf16-v1",
                "pageNumber": 1,
                "itemId": "item-1",
                "start": 0,
                "end": 5,
                "text": "hello",
                "source": "manual",
                "action": "redact",
            }
        ],
        expectedRevision=4,
    )

    with pytest.raises(HTTPException) as exc_info:
        await redactions.apply_redactions(
            document_id="document-123",
            request=request,
            current_user=CURRENT_USER,
        )

    assert exc_info.value.status_code == 409


@pytest.mark.anyio
async def test_get_redaction_run_status_returns_progress(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {
            "documentId": document_id,
        },
    )

    monkeypatch.setattr(
        redactions,
        "get_redaction_run",
        lambda run_id: {
            "documentId": "document-123",
            "runId": run_id,
            "status": "processing",
            "processingProgress": 67,
        },
    )

    response = await redactions.get_redaction_run_status(
        document_id="document-123",
        run_id="run-123",
        current_user=CURRENT_USER,
    )

    assert response == {
        "documentId": "document-123",
        "runId": "run-123",
        "status": "processing",
        "processingProgress": 67,
    }


@pytest.mark.anyio
async def test_get_redaction_run_status_returns_superseded_run_state(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {
            "documentId": document_id,
            "currentRedactionRunId": "run-new",
        },
    )

    monkeypatch.setattr(
        redactions,
        "get_redaction_run",
        lambda run_id: {
            "documentId": "document-123",
            "runId": run_id,
            "status": "cancelled",
            "processingProgress": 58,
        },
    )

    response = await redactions.get_redaction_run_status(
        document_id="document-123",
        run_id="run-old",
        current_user=CURRENT_USER,
    )

    assert response == {
        "documentId": "document-123",
        "runId": "run-old",
        "status": "cancelled",
        "processingProgress": 58,
    }


@pytest.mark.anyio
async def test_get_redaction_run_status_returns_404_for_wrong_document(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {
            "documentId": document_id,
        },
    )

    monkeypatch.setattr(
        redactions,
        "get_redaction_run",
        lambda run_id: {
            "documentId": "different-document",
            "runId": run_id,
            "status": "processing",
            "processingProgress": 40,
        },
    )

    with pytest.raises(HTTPException) as exc_info:
        await redactions.get_redaction_run_status(
            document_id="document-123",
            run_id="run-123",
            current_user=CURRENT_USER,
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Redaction run not found"


@pytest.mark.anyio
async def test_cancel_redactions_cancels_current_run(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {
            "documentId": document_id,
        },
    )

    captured = {}

    def fake_cancel_redaction_run(**kwargs):
        captured.update(kwargs)
        return True

    monkeypatch.setattr(
        redactions,
        "cancel_redaction_run",
        fake_cancel_redaction_run,
    )

    response = await redactions.cancel_redactions(
        document_id="document-123",
        run_id="run-123",
        current_user=CURRENT_USER,
    )

    assert response == {
        "documentId": "document-123",
        "runId": "run-123",
        "status": "cancelled",
    }

    assert captured == {
        "document_id": "document-123",
        "run_id": "run-123",
    }


@pytest.mark.anyio
async def test_cancel_redactions_returns_409_for_non_current_run(
    monkeypatch,
):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {
            "documentId": document_id,
        },
    )

    monkeypatch.setattr(
        redactions,
        "cancel_redaction_run",
        lambda **kwargs: False,
    )

    with pytest.raises(HTTPException) as exc_info:
        await redactions.cancel_redactions(
            document_id="document-123",
            run_id="old-run",
            current_user=CURRENT_USER,
        )

    assert exc_info.value.status_code == 409


@pytest.mark.anyio
async def test_save_redaction_decisions_checks_ownership_before_write(
    monkeypatch,
):
    def reject_document(
        document_id,
        user_id,
    ):
        raise redactions.HTTPException(
            status_code=404,
            detail="Document not found",
        )

    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        reject_document,
    )

    save_called = False

    def fake_save_redaction_decisions(**kwargs):
        nonlocal save_called
        save_called = True

        return {
            "saved": True,
            "revision": 1,
        }

    monkeypatch.setattr(
        redactions,
        "save_redaction_decisions",
        fake_save_redaction_decisions,
    )

    request = redactions.SaveRedactionDecisionsRequest(
        documentId="document-123",
        decisions=[],
        expectedRevision=0,
    )

    with pytest.raises(redactions.HTTPException) as exc_info:
        await redactions.save_document_redaction_decisions(
            "document-123",
            request,
            current_user=CURRENT_USER,
        )

    assert exc_info.value.status_code == 404
    assert save_called is False


@pytest.mark.anyio
async def test_save_numbered_image_area_metadata(monkeypatch):
    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {"documentId": document_id},
    )

    captured = {}

    def save(**kwargs):
        captured.update(kwargs)
        return {"saved": True, "revision": 5}

    monkeypatch.setattr(redactions, "save_redaction_decisions", save)

    decision = {
        "kind": "image_area",
        "pageNumber": 1,
        "imageId": "image-1",
        "areaId": "area-5",
        "areaNumber": 5,
        "rect": {
            "x0": 0.1,
            "y0": 0.2,
            "x1": 0.5,
            "y1": 0.6,
        },
        "action": "redact",
        "source": "manual",
    }

    request = SaveRedactionDecisionsRequest(
        documentId="document-123",
        decisions=[decision],
        imageAreaCounters={"1:image-1": 7},
        expectedRevision=4,
    )

    response = await redactions.save_document_redaction_decisions(
        "document-123",
        request,
        current_user=CURRENT_USER,
    )

    assert response["revision"] == 5
    assert captured["expected_revision"] == 4

    assert captured["decisions_json"] == {
        "documentId": "document-123",
        "decisions": [decision],
        "imageAreaCounters": {"1:image-1": 7},
    }


@pytest.mark.anyio
async def test_invalid_image_area_numbering_returns_422(monkeypatch):
    from app.services.image_area_numbering import ImageAreaNumberingError

    monkeypatch.setattr(
        redactions,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {"documentId": document_id},
    )

    def reject(**kwargs):
        raise ImageAreaNumberingError(
            "Image area counters cannot decrease or be removed"
        )

    monkeypatch.setattr(redactions, "save_redaction_decisions", reject)

    request = SaveRedactionDecisionsRequest(
        documentId="document-123",
        decisions=[],
        imageAreaCounters={},
        expectedRevision=4,
    )

    with pytest.raises(HTTPException) as exc_info:
        await redactions.save_document_redaction_decisions(
            "document-123",
            request,
            current_user=CURRENT_USER,
        )

    assert exc_info.value.status_code == 422
