import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pymupdf
import pytest

from app.models.document import Document

from app.services import (
    document_processing_service as service,
    document_store,
)

from app.services.document_processing_failures import (
    UNSUPPORTED_PDF_CONTENT,
    REVIEW_CONTENT_INCOMPLETE,
    ReviewAssetIntegrityError,
)

from app.workers import (
    document_processing_worker as worker,
)

from justice_redact.pdf_handler.validation import (
    UnsupportedPdfContentError,
)

from justice_redact.pdf_handler.validation.review_content_audit import (
    ReviewContentIntegrityError,
)


@pytest.fixture
def pipeline_context(tmp_path, monkeypatch):
    source = tmp_path / "test-source.pdf"

    with pymupdf.open() as doc:
        page = doc.new_page()

        pixmap = pymupdf.Pixmap(
            pymupdf.csRGB,
            pymupdf.IRect(0, 0, 20, 20),
            False,
        )

        pixmap.clear_with(128)

        page.insert_image(
            pymupdf.Rect(30, 30, 150, 150),
            pixmap=pixmap,
        )

        doc.save(source)

    pages = [{
        "pageNumber": 1,
        "pageId": "doc_001_p0001",
        "textItems": [],
        "tables": [],
        "images": [{
            "imageId": "doc_001_p0001_img_0001",
            "imageRecordId": None,
            "imageUrl": None,
            "alt": "Document image",
            "pageNumber": 1,
            "bbox": {
                "x0": 30.0,
                "y0": 30.0,
                "x1": 150.0,
                "y1": 150.0,
            },
        }],
    }]

    downloaded_paths = []

    def download(_key, destination):
        downloaded_paths.append(destination)
        shutil.copyfile(source, destination)

    document = {
        "documentId": "document-1",
        "documentType": "dps",
        "filename": "example.pdf",
        "processingProgress": 0,
        "subjectName": "",
        "subjectPrisonNumber": "",
        "otherPhrases": "",
    }

    monkeypatch.setattr(
        service,
        "get_document",
        lambda _document_id: document,
    )

    monkeypatch.setattr(
        service,
        "download_file_from_s3",
        download,
    )

    runtime_builder = Mock(
        return_value=SimpleNamespace(
            analyser_cache={},
            postprocessor_cache={},
        )
    )

    monkeypatch.setattr(
        service,
        "build_detection_runtime",
        runtime_builder,
    )

    monkeypatch.setattr(
        service,
        "get_justice_redact_commit_sha",
        lambda: "a" * 40,
    )

    detection_session = Mock()
    detection_session.finalize.return_value = []

    detection_session.processing_snapshot.return_value = {
        "page_text": [{
            "page_number": 1,
            "section_label": "full_document",
            "text": "",
            "source_spans": [],
        }],
        "model_configuration": {},
    }
    session_builder = Mock(return_value=detection_session)
    monkeypatch.setattr(service, "DocumentDetectionSession", session_builder)

    detect = Mock(
        return_value=(
            {
                "summary": {
                    "totalTextItems": 0,
                },
                "pages": pages,
                "findings": [],
            },
            SimpleNamespace(
                model_dump=lambda: {"pages": []},
            ),
        ),
    )

    monkeypatch.setattr(
        service,
        "detect_for_review_chunk_with_document",
        detect,
    )

    monkeypatch.setattr(
        service,
        "update_document_processing_progress",
        Mock(return_value=True),
    )

    monkeypatch.setattr(
        service,
        "_log_memory_snapshot",
        Mock(),
    )

    upload_json = Mock()
    upload_file = Mock()
    publish = Mock(return_value=True)

    monkeypatch.setattr(
        service,
        "upload_json_to_s3",
        upload_json,
    )

    monkeypatch.setattr(
        service,
        "upload_file_to_s3",
        upload_file,
    )

    monkeypatch.setattr(
        service,
        "publish_review_result_if_processing_owner",
        publish,
    )

    return SimpleNamespace(
        source=source,
        document=document,
        pages=pages,
        detect=detect,
        runtime_builder=runtime_builder,
        session_builder=session_builder,
        detection_session=detection_session,
        publish=publish,
        upload_file=upload_file,
        upload_json=upload_json,
        downloaded_paths=downloaded_paths,
    )


def _run_pipeline(document_type="dps"):
    service.process_document_pipeline(
        "document-1",
        document_type,
        job_id="job-1",
        claim_id="claim-1",
    )


def test_unsupported_pdf_stops_before_ai_processing(
    pipeline_context,
):
    with pymupdf.open(
        pipeline_context.source
    ) as doc:
        doc[0].draw_circle(
            (250, 250),
            25,
        )

        doc.saveIncr()

    with pytest.raises(
        UnsupportedPdfContentError
    ):
        _run_pipeline()

    pipeline_context.runtime_builder.assert_not_called()
    pipeline_context.detect.assert_not_called()
    pipeline_context.upload_json.assert_not_called()
    pipeline_context.publish.assert_not_called()

    assert all(
        not path.exists()
        for path in pipeline_context.downloaded_paths
    )


def test_valid_pipeline_enables_audit_and_publishes(
    pipeline_context,
):
    _run_pipeline()

    assert (
        pipeline_context.detect.call_args
        .kwargs["validate_content"]
        is True
    )

    assert callable(
        pipeline_context.detect.call_args
        .kwargs["check_active"]
    )

    assert pipeline_context.detect.call_args.kwargs["detection_session"] is pipeline_context.detection_session
    pipeline_context.detection_session.finalize.assert_called_once()
    pipeline_context.upload_file.assert_called_once()
    pipeline_context.publish.assert_called_once()

    review = (
        pipeline_context.publish.call_args
        .kwargs["review_json"]
    )

    assert review["status"] == "ready_for_review"
    assert review["summary"]["totalPages"] == 1
    assert review["processingAssets"]["claimId"] == "claim-1"

    preview_path = (
        pipeline_context.upload_file.call_args.args[0]
    )

    assert not Path(preview_path).exists()

    assert all(
        not path.exists()
        for path in pipeline_context.downloaded_paths
    )


@pytest.mark.parametrize(
    ("document_type", "effective_type"),
    [
        ("nomis", "nomis"),
        ("dps", "dps"),
        ("dps_multi", "dps_multi"),
        ("unidentified", "nomis"),
    ],
)
def test_processing_uses_the_persisted_document_type(
    pipeline_context, document_type, effective_type
):
    pipeline_context.document["documentType"] = document_type

    _run_pipeline(document_type)

    assert pipeline_context.runtime_builder.call_args.kwargs["doc_type"] == effective_type
    pipeline_context.publish.assert_called_once()

    published = pipeline_context.publish.call_args.kwargs

    assert published["justice_redact_commit_sha"] == "a" * 40

    assert published["model_configuration"]["document_type"] == (
        document_type
    )

    assert published["model_configuration"]["effective_document_type"] == (
        effective_type
    )

    assert published["page_text"][0]["page_number"] == 1


def test_real_worker_finalizes_cross_chunk_alert_once(pipeline_context, monkeypatch):
    from justice_redact.detection.document_session import DocumentDetectionSession
    from justice_redact.detection.review import detect_for_review_chunk_with_document
    from justice_redact.detection.runtime import build_detection_runtime
    from justice_redact.presidio_settings import analysers

    class EmptyComprehend:
        def detect_pii_entities(self, **kwargs):
            return {"Entities": []}

    monkeypatch.setattr(analysers, "build_comprehend_client", EmptyComprehend)
    monkeypatch.setattr(service, "DocumentDetectionSession", DocumentDetectionSession)
    monkeypatch.setattr(service, "detect_for_review_chunk_with_document", detect_for_review_chunk_with_document)
    monkeypatch.setattr(service, "build_detection_runtime", build_detection_runtime)
    monkeypatch.setattr(service, "PDF_PROCESSING_CHUNK_SIZE", 1)
    pipeline_context.document["documentType"] = "dps_multi"

    note = [
        "Case note", "Type Alert", "Sub type Made Active",
        "Creation date time 1 January 2000, 1:00:00 am",
        "Happened date 1 January 2000, 12:00:00 pm",
        "Author name Joe Bloggs", "Location Example", "Text",
        "Alert Risk and Domestic Violence Perpetrator made active.",
    ]
    pipeline_context.source.unlink()
    with pymupdf.open() as pdf:
        for lines in [note[:5], note[5:]]:
            page = pdf.new_page()
            for index, line in enumerate(lines):
                page.insert_text((40, 55 + 24 * index), line, fontsize=10)
        pdf.save(pipeline_context.source)

    _run_pipeline("dps_multi")

    pipeline_context.publish.assert_called_once()
    published = pipeline_context.publish.call_args.kwargs["review_json"]
    assert published["summary"]["totalPages"] == 2

    captured = pipeline_context.publish.call_args.kwargs

    assert [
        page["page_number"] for page in captured["page_text"]
    ] == [1, 2]

    assert "Case note" in captured["page_text"][0]["text"]

    assert (
        "Alert Risk and Domestic Violence Perpetrator made active."
        in captured["page_text"][1]["text"]
    )

    assert captured["model_configuration"]["effective_document_type"] == (
        "dps_multi"
    )

    assert "full_document" in captured["model_configuration"][
        "section_policies"
    ]
    assert [
        f["entityText"] for f in published["findings"] if f["entityType"] == "SYSTEM_ALERT"
    ] == note
    assert len({f["id"] for f in published["findings"]}) == len(published["findings"])
    assert {f["pageNumber"] for f in published["findings"]} == {1, 2}


def test_document_context_failure_prevents_publication(pipeline_context):
    pipeline_context.detection_session.finalize.side_effect = ReviewContentIntegrityError(
        "INVALID_DETECTION_RESULT_RANGE"
    )
    with pytest.raises(ReviewContentIntegrityError):
        _run_pipeline()
    pipeline_context.publish.assert_not_called()


def test_chunk_local_findings_prevent_premature_publication(pipeline_context):
    pipeline_context.detect.return_value[0]["findings"].append({"id": "unexpected"})
    with pytest.raises(ReviewAssetIntegrityError, match="UNEXPECTED_CHUNK_LOCAL_FINDINGS"):
        _run_pipeline()
    pipeline_context.detection_session.finalize.assert_not_called()
    pipeline_context.publish.assert_not_called()


def test_missing_review_page_prevents_publication(
    pipeline_context,
):
    pipeline_context.pages.clear()

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="REVIEW_PAGE_SEQUENCE_MISMATCH",
    ):
        _run_pipeline()

    pipeline_context.publish.assert_not_called()


def test_missing_image_bounds_prevent_publication(
    pipeline_context,
):
    pipeline_context.pages[0]["images"][0]["bbox"] = None

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="INVALID_REVIEW_IMAGE_BOUNDS",
    ):
        _run_pipeline()

    pipeline_context.upload_file.assert_not_called()
    pipeline_context.publish.assert_not_called()


def test_missing_preview_prevents_publication(
    pipeline_context,
    monkeypatch,
):
    monkeypatch.setattr(
        service,
        "render_pdf_region_to_png",
        Mock(),
    )

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="IMAGE_PREVIEW_NOT_GENERATED",
    ):
        _run_pipeline()

    pipeline_context.upload_file.assert_not_called()
    pipeline_context.publish.assert_not_called()


def test_invalid_preview_prevents_publication(
    pipeline_context,
    monkeypatch,
):
    def invalid_preview(**kwargs):
        kwargs["output_path"].write_bytes(
            b"Invalid PNG"
        )

    monkeypatch.setattr(
        service,
        "render_pdf_region_to_png",
        invalid_preview,
    )

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="INVALID_IMAGE_PREVIEW_FORMAT",
    ):
        _run_pipeline()

    pipeline_context.upload_file.assert_not_called()
    pipeline_context.publish.assert_not_called()


def test_source_integrity_failure_prevents_publication(
    pipeline_context,
):
    pipeline_context.detect.side_effect = (
        ReviewContentIntegrityError(
            "SOURCE_TEXT_NOT_REPRESENTED",
            page_number=1,
        )
    )

    with pytest.raises(
        ReviewContentIntegrityError
    ):
        _run_pipeline()

    pipeline_context.upload_json.assert_not_called()
    pipeline_context.publish.assert_not_called()


def _message():
    return {
        "ReceiptHandle": "receipt-1",
        "Attributes": {
            "ApproximateReceiveCount": "1",
        },
        "Body": json.dumps({
            "schemaVersion": 1,
            "jobType": "document_processing",
            "jobId": "job-1",
            "documentId": "document-1",
        }),
    }


@pytest.fixture
def worker_context(monkeypatch):
    document = {
        "documentId": "document-1",
        "documentType": "dps",
        "processingJobId": "job-1",
        "status": "queued",
        "errorMessage": None,
    }

    monkeypatch.setattr(
        worker,
        "get_document",
        Mock(return_value=document),
    )

    claim = Mock(return_value=True)
    process = Mock()
    fail = Mock(return_value=True)
    delete = Mock()
    notify = Mock(return_value=True)

    for name, mock in (
        ("try_claim_document_processing", claim),
        ("process_document_pipeline", process),
        ("fail_document_processing_attempt", fail),
        ("delete_document_processing_message", delete),
        ("send_ready_notification_if_pending", notify),
        ("run_processing_heartbeat", Mock()),
    ):
        monkeypatch.setattr(
            worker,
            name,
            mock,
        )

    return SimpleNamespace(
        document=document,
        claim=claim,
        process=process,
        fail=fail,
        delete=delete,
        notify=notify,
    )


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        (
            UnsupportedPdfContentError(
                "VECTOR_GRAPHIC",
                page_number=1,
            ),
            UNSUPPORTED_PDF_CONTENT,
        ),
        (
            ReviewContentIntegrityError(
                "SOURCE_TEXT_NOT_REPRESENTED",
                page_number=1,
            ),
            REVIEW_CONTENT_INCOMPLETE,
        ),
        (
            ReviewAssetIntegrityError(
                "IMAGE_PREVIEW_NOT_GENERATED",
                page_number=1,
            ),
            REVIEW_CONTENT_INCOMPLETE,
        ),
    ],
)
def test_validation_failure_is_immediately_terminal(
    worker_context,
    failure,
    expected_code,
):
    worker_context.process.side_effect = failure

    worker.process_sqs_message(
        _message()
    )

    arguments = worker_context.fail.call_args.kwargs

    assert arguments["terminal"] is True
    assert arguments["failure_code"] == expected_code

    worker_context.delete.assert_called_once_with(
        receipt_handle="receipt-1",
    )

    worker_context.notify.assert_not_called()


def test_validation_failure_with_lost_claim_is_not_acknowledged(
    worker_context,
):
    worker_context.process.side_effect = (
        ReviewAssetIntegrityError(
            "IMAGE_PREVIEW_NOT_GENERATED"
        )
    )

    worker_context.fail.return_value = False

    worker.process_sqs_message(
        _message()
    )

    worker_context.fail.assert_called_once()
    worker_context.delete.assert_not_called()
    worker_context.notify.assert_not_called()


def test_duplicate_failed_validation_message_is_discarded(
    worker_context,
):
    worker_context.document["status"] = "failed"

    worker_context.document["errorMessage"] = (
        UNSUPPORTED_PDF_CONTENT
    )

    worker.process_sqs_message(
        _message()
    )

    worker_context.claim.assert_not_called()
    worker_context.process.assert_not_called()
    worker_context.notify.assert_not_called()

    worker_context.delete.assert_called_once()


def test_failure_message_delete_error_can_be_recovered(
    worker_context,
):
    worker_context.process.side_effect = (
        ReviewAssetIntegrityError(
            "IMAGE_PREVIEW_NOT_GENERATED"
        )
    )

    worker_context.delete.side_effect = [
        RuntimeError("SQS temporarily unavailable"),
        None,
    ]

    with pytest.raises(RuntimeError):
        worker.process_sqs_message(
            _message()
        )

    # Simulate the terminal failure committed before
    # the unsuccessful SQS acknowledgement.
    worker_context.document["status"] = "failed"

    worker_context.document["errorMessage"] = (
        REVIEW_CONTENT_INCOMPLETE
    )

    worker.process_sqs_message(
        _message()
    )

    worker_context.claim.assert_called_once()
    worker_context.process.assert_called_once()
    worker_context.fail.assert_called_once()
    worker_context.notify.assert_not_called()

    assert worker_context.delete.call_count == 2


def test_terminal_failure_code_is_persisted(
    monkeypatch,
):
    session = MagicMock()

    session.execute.return_value.rowcount = 1

    factory = MagicMock()

    factory.return_value.__enter__.return_value = (
        session
    )

    monkeypatch.setattr(
        document_store,
        "SessionLocal",
        factory,
    )

    recorded = (
        document_store.fail_document_processing_attempt(
            document_id="document-1",
            job_id="job-1",
            claim_id="claim-1",
            terminal=True,
            failure_code=UNSUPPORTED_PDF_CONTENT,
        )
    )

    assert recorded is True

    statement = session.execute.call_args.args[0]
    parameters = statement.compile().params

    assert (
        parameters["error_message"]
        == UNSUPPORTED_PDF_CONTENT
    )

    assert parameters["status"] == "failed"

    session.commit.assert_called_once()


@pytest.mark.parametrize(
    ("status", "error_message", "expected_code"),
    [
        (
            "failed",
            UNSUPPORTED_PDF_CONTENT,
            UNSUPPORTED_PDF_CONTENT,
        ),
        (
            "failed",
            REVIEW_CONTENT_INCOMPLETE,
            REVIEW_CONTENT_INCOMPLETE,
        ),
        (
            "failed",
            "An arbitrary exception message",
            None,
        ),
        (
            "processing",
            UNSUPPORTED_PDF_CONTENT,
            None,
        ),
        (
            "ready_for_review",
            REVIEW_CONTENT_INCOMPLETE,
            None,
        ),
    ],
)
def test_document_status_exposes_recognised_failure_code(
    status,
    error_message,
    expected_code,
):
    document = Document(
        document_id="document-1",
        filename="example.pdf",
        status=status,
        error_message=error_message,
    )

    result = document_store.document_to_dict(
        document
    )

    assert (
        result["processingFailureCode"]
        == expected_code
    )


def test_processing_commit_sha_uses_installed_metadata(monkeypatch):
    metadata = json.dumps({
        "vcs_info": {
            "vcs": "git",
            "commit_id": "b" * 40,
        }
    })

    monkeypatch.setattr(
        service,
        "distribution",
        lambda name: SimpleNamespace(
            read_text=lambda filename: metadata,
            locate_file=lambda filename: (
                service.justice_redact.__path__[0]
            ),
        ),
    )

    assert service.get_justice_redact_commit_sha() == "b" * 40


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        "invalid-json",
        "{}",
        json.dumps({"vcs_info": {"vcs": "git", "commit_id": "invalid"}}),
        json.dumps({"vcs_info": {"vcs": "other", "commit_id": "a" * 40}}),
    ],
)
def test_processing_commit_sha_rejects_invalid_metadata(
    monkeypatch,
    metadata,
):
    monkeypatch.setattr(
        service,
        "distribution",
        lambda name: SimpleNamespace(
            read_text=lambda filename: metadata,
            locate_file=lambda filename: (
                service.justice_redact.__path__[0]
            ),
        ),
    )

    with pytest.raises(
        RuntimeError,
        match="JUSTICE_REDACT_COMMIT_UNAVAILABLE",
    ):
        service.get_justice_redact_commit_sha()


def test_processing_commit_sha_rejects_unverified_import_location(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(
        service,
        "distribution",
        lambda name: SimpleNamespace(
            locate_file=lambda filename: tmp_path / "justice_redact",
            read_text=lambda filename: json.dumps({
                "vcs_info": {
                    "vcs": "git",
                    "commit_id": "a" * 40,
                }
            }),
        ),
    )

    with pytest.raises(
        RuntimeError,
        match="JUSTICE_REDACT_COMMIT_UNAVAILABLE",
    ):
        service.get_justice_redact_commit_sha()
