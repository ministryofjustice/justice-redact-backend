from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import gzip
import json
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import ClientError

from app.cli import data_extractor


NOW = datetime(
    2027, 1, 1, 1, 0, tzinfo=timezone.utc
)


class FakeS3Client:
    def __init__(self):
        self.objects = {}
        self.put_calls = []
        self.fail_manifest = False

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError(
                {
                    "Error": {"Code": "404"},
                    "ResponseMetadata": {
                        "HTTPStatusCode": 404,
                    },
                },
                "HeadObject",
            )

        item = self.objects[Key]

        return {
            "Metadata": item["Metadata"],
            "ContentLength": len(item["Body"]),
        }

    def put_object(self, **kwargs):
        key = kwargs["Key"]

        if self.fail_manifest and "/daily/" in key:
            raise RuntimeError("Simulated manifest failure")

        if key in self.objects:
            raise ClientError(
                {
                    "Error": {"Code": "PreconditionFailed"},
                    "ResponseMetadata": {
                        "HTTPStatusCode": 412,
                    },
                },
                "PutObject",
            )

        assert kwargs["IfNoneMatch"] == "*"

        self.objects[key] = kwargs
        self.put_calls.append(kwargs)

    def read_json(self, key):
        item = self.objects[key]
        body = item["Body"]

        if item.get("ContentEncoding") == "gzip":
            body = gzip.decompress(body)

        return json.loads(body)


class FakeLockConnection:
    def __init__(self):
        self.locked = False

    def execute(self, query, parameters):
        if "pg_try_advisory_lock" in query:
            self.locked = True
            return SimpleNamespace(
                fetchone=lambda: {"acquired": True}
            )

        if "pg_advisory_unlock" in query:
            self.locked = False
            return SimpleNamespace()

        raise AssertionError("Unexpected SQL statement")


@pytest.fixture
def writer():
    return data_extractor.S3Writer(
        FakeS3Client(),
        "alpha-app-justice-redact-dev",
        "justice-redact-rds",
    )


@pytest.fixture
def snapshot():
    document_id = "document-123"

    def run(run_id, status, version):
        return {
            "run_id": run_id,
            "document_id": document_id,
            "review_revision": 4,
            "status": status,
            "export_version": version,
            "processing_progress": (
                100 if status == "completed" else 0
            ),
            "decisions_snapshot": {
                "decisions": [{"id": "decision-1"}],
            },
            "attempt_count": 1,
            "page_counts": {"totalPages": 1},
            "error_message": None,
            "created_at": NOW,
            "started_at": NOW,
            "completed_at": NOW,
            "cancelled_at": None,
        }

    return {
        "document": {
            "document_id": document_id,
            "filename": "example.pdf",
            "status": "redaction_complete",
            "document_type": "dps_multi",
            "processing_job_id": "processing-job-1",
            "processing_attempt_count": 1,
            "created_at": NOW,
            "updated_at": NOW,
            "processing_started_at": NOW,
            "processing_completed_at": NOW,
            "current_redaction_run_id": "run-3",
            "data_revision": 9,
            "extracted_revision": 3,
            "error_message": None,
        },
        "review_result": {
            "document_id": document_id,
            "review_json": {
                "filename": "example.pdf",
                "status": "ready_for_review",
                "summary": {
                    "totalPages": 1,
                    "totalFindings": 1,
                },
                "subjectDetails": {
                    "subjectName": "Example Subject",
                },
                "pages": [],
                "findings": [{"id": "finding-1"}],
                "processingAssets": {
                    "claimId": "internal-claim",
                },
            },
            "page_text": [{
                "page_number": 1,
                "section_label": "full_document",
                "text": "Example case text",
                "source_spans": [],
            }],
            "justice_redact_commit_sha": "a" * 40,
            "model_configuration": {
                "document_type": "dps_multi",
                "effective_document_type": "dps_multi",
            },
        },
        "redaction_decisions": {
            "document_id": document_id,
            "revision": 5,
            "decisions_json": {"decisions": []},
            "updated_at": NOW,
        },
        "redaction_runs": [
            run("run-1", "completed", 1),
            run("run-2", "failed", None),
            run("run-3", "completed", 2),
        ],
    }


def test_parse_s3_destination_adds_export_prefix():
    assert data_extractor.parse_s3_destination(
        "s3://alpha-app-justice-redact-dev/"
    ) == (
        "alpha-app-justice-redact-dev",
        "justice-redact-rds",
    )


def test_parse_s3_destination_preserves_existing_prefix():
    assert data_extractor.parse_s3_destination(
        "s3://alpha-app-justice-redact-dev/existing/"
    ) == (
        "alpha-app-justice-redact-dev",
        "existing/justice-redact-rds",
    )


def test_serialise_row_is_deterministic():
    first = {"document_id": "document-123", "updated_at": NOW}
    second = {"updated_at": NOW, "document_id": "document-123"}

    assert data_extractor.serialise_row(first) == (
        data_extractor.serialise_row(second)
    )


def test_s3_write_is_immutable_and_repeatable(writer):
    first = writer.write_json(
        "test.json.gz",
        {"value": 1},
    )

    second = writer.write_json(
        "test.json.gz",
        {"value": 1},
    )

    assert first == second
    assert len(writer.client.put_calls) == 1

    assert writer.client.read_json(first["key"]) == {
        "value": 1
    }

    with pytest.raises(
        RuntimeError,
        match="EXTRACTOR_S3_CONTENT_MISMATCH",
    ):
        writer.write_json(
            "test.json.gz",
            {"value": 2},
        )

    assert len(writer.client.put_calls) == 1


def test_installed_s3_client_supports_conditional_writes():
    client = boto3.client(
        "s3",
        region_name="eu-west-2",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )

    operation = client.meta.service_model.operation_model(
        "PutObject"
    )

    assert "IfNoneMatch" in operation.input_shape.members


def test_publish_document_preserves_processing_and_exports(
    writer,
    snapshot,
):
    entry = data_extractor.publish_document(
        writer,
        snapshot,
    )

    metadata = writer.client.read_json(
        entry["processing_metadata"]["key"]
    )

    assert metadata["document_type"] == "dps_multi"
    assert metadata["justice_redact_commit_sha"] == "a" * 40
    assert metadata["data_availability"]["page_text"] is True
    assert "processingAssets" not in metadata

    pages = writer.client.read_json(
        metadata["artifacts"]["page_text"]["key"]
    )

    assert pages["pages"][0]["text"] == "Example case text"

    exports = entry["successful_exports"]

    assert [item["export_version"] for item in exports] == [1, 2]
    assert entry["latest_successful_export"]["run_id"] == "run-3"

    assert exports[1]["artifact"]["key"].endswith(
        "/exports/version-000002.json.gz"
    )

    applied = writer.client.read_json(
        exports[1]["artifact"]["key"]
    )

    assert applied["decisions_snapshot"] == {
        "decisions": [{"id": "decision-1"}],
    }

    state = writer.client.read_json(
        entry["document_state"]["key"]
    )

    assert state["document"]["data_revision"] == 9
    assert "extracted_revision" not in state["document"]

    assert state["redaction_decisions"]["revision"] == 5

    failed = next(
        run for run in state["redaction_runs"]
        if run["run_id"] == "run-2"
    )

    assert failed["status"] == "failed"
    assert failed["export_version"] is None
    assert "decisions_snapshot" in failed


def test_repeated_publication_does_not_create_duplicate_objects(
    writer,
    snapshot,
):
    first = data_extractor.publish_document(writer, snapshot)

    count = len(writer.client.put_calls)

    second = data_extractor.publish_document(writer, snapshot)

    assert first == second
    assert len(writer.client.put_calls) == count


def test_legacy_processing_data_remains_explicitly_unknown(
    writer,
    snapshot,
):
    legacy = deepcopy(snapshot)

    legacy["review_result"].update({
        "page_text": None,
        "justice_redact_commit_sha": None,
        "model_configuration": None,
    })

    legacy["review_result"]["review_json"]["pages"] = [
        {"pageNumber": 1, "textItems": []}
    ]

    entry = data_extractor.publish_document(writer, legacy)

    metadata = writer.client.read_json(
        entry["processing_metadata"]["key"]
    )

    assert metadata["justice_redact_commit_sha"] is None
    assert metadata["model_configuration"] is None
    assert metadata["effective_document_type"] is None

    assert metadata["data_availability"]["page_text"] is False
    assert metadata["data_availability"]["legacy_review_pages"] is True
    assert "legacy_review_pages" in metadata["artifacts"]


def test_manifest_is_published_before_acknowledgement(
    monkeypatch,
    writer,
    snapshot,
):
    connection = FakeLockConnection()

    monkeypatch.setattr(
        data_extractor,
        "fetch_candidate_document_ids",
        lambda connection: ["document-123"],
    )

    monkeypatch.setattr(
        data_extractor,
        "fetch_document_snapshot",
        lambda connection, document_id: snapshot,
    )

    acknowledged = []

    def acknowledge(connection, entries):
        manifests = [
            key for key in writer.client.objects
            if "/daily/date=2027-01-01/" in key
        ]

        assert len(manifests) == 1

        manifest = writer.client.read_json(manifests[0])

        assert manifest["document_count"] == 1
        assert manifest["status"] == "complete"
        assert manifest["documents"][0]["data_revision"] == 9

        acknowledged.extend(entries)

    monkeypatch.setattr(
        data_extractor,
        "acknowledge",
        acknowledge,
    )

    assert data_extractor.run_extraction(
        connection,
        writer,
        now=NOW,
    ) == 1

    assert acknowledged[0]["data_revision"] == 9
    assert connection.locked is False


def test_manifest_failure_does_not_acknowledge_documents(
    monkeypatch,
    writer,
    snapshot,
):
    connection = FakeLockConnection()

    monkeypatch.setattr(
        data_extractor,
        "fetch_candidate_document_ids",
        lambda connection: ["document-123"],
    )

    monkeypatch.setattr(
        data_extractor,
        "fetch_document_snapshot",
        lambda connection, document_id: snapshot,
    )

    acknowledge = Mock()

    monkeypatch.setattr(
        data_extractor,
        "acknowledge",
        acknowledge,
    )

    writer.client.fail_manifest = True

    with pytest.raises(
        RuntimeError,
        match="Simulated manifest failure",
    ):
        data_extractor.run_extraction(
            connection,
            writer,
            now=NOW,
        )

    acknowledge.assert_not_called()
    assert connection.locked is False

    initial_objects = len(writer.client.objects)

    writer.client.fail_manifest = False

    assert data_extractor.run_extraction(
        connection,
        writer,
        now=NOW,
    ) == 1

    acknowledge.assert_called_once()

    # Retry publishes only the missing manifest.
    assert len(writer.client.objects) == initial_objects + 1


def test_failed_document_does_not_block_successful_documents(
    monkeypatch,
    writer,
    snapshot,
):
    connection = FakeLockConnection()

    monkeypatch.setattr(
        data_extractor,
        "fetch_candidate_document_ids",
        lambda connection: ["document-123", "document-456"],
    )

    def fetch_snapshot(connection, document_id):
        if document_id == "document-456":
            raise RuntimeError("EXTRACTOR_MISSING_REVIEW_RESULT")

        return snapshot

    monkeypatch.setattr(
        data_extractor,
        "fetch_document_snapshot",
        fetch_snapshot,
    )

    acknowledge = Mock()

    monkeypatch.setattr(
        data_extractor,
        "acknowledge",
        acknowledge,
    )

    with pytest.raises(
        RuntimeError,
        match="EXTRACTOR_DOCUMENT_FAILURES",
    ):
        data_extractor.run_extraction(
            connection,
            writer,
            now=NOW,
        )

    acknowledged = acknowledge.call_args.args[1]

    assert len(acknowledged) == 1
    assert acknowledged[0]["document_id"] == "document-123"

    manifests = [
        key for key in writer.client.objects
        if "/daily/" in key
    ]

    manifest = writer.client.read_json(manifests[0])

    assert manifest["status"] == "partial"
    assert manifest["document_count"] == 1
    assert manifest["failed_document_count"] == 1
    assert connection.locked is False


def test_error_metadata_does_not_expose_arbitrary_messages():
    row = data_extractor.safe_error_metadata({
        "status": "failed",
        "error_message": "Sensitive unexpected error details",
    })

    assert "error_message" not in row
    assert row["error_recorded"] is True
    assert row["error_code"] is None

    known = data_extractor.safe_error_metadata({
        "error_message": "REVIEW_CONTENT_INCOMPLETE",
    })

    assert known["error_code"] == "REVIEW_CONTENT_INCOMPLETE"


@pytest.mark.parametrize(
    ("status", "eligible"),
    [
        ("ready_for_review", True),
        ("applying_redactions", True),
        ("redaction_complete", True),
        ("redaction_failed", True),
        ("uploaded", False),
        ("enqueueing", False),
        ("enqueue_failed", False),
        ("queued", False),
        ("processing", False),
        ("retrying", False),
        ("failed", False),
        ("abandoned", False),
    ],
)
@pytest.mark.parametrize("completed_at", [None, NOW])
def test_snapshot_eligibility_uses_workflow_status(
    snapshot,
    status,
    eligible,
    completed_at,
):
    document = {
        **snapshot["document"],
        "status": status,
        "processing_completed_at": completed_at,
    }

    connection = Mock()
    connection.transaction.return_value = nullcontext()

    queries = []

    def execute(query, parameters=None):
        if query.startswith("SET TRANSACTION"):
            return SimpleNamespace()

        queries.append(query)

        if query == data_extractor.DOCUMENT_QUERY:
            return SimpleNamespace(
                fetchone=lambda: document,
            )

        if query == data_extractor.REVIEW_RESULT_QUERY:
            return SimpleNamespace(
                fetchone=lambda: snapshot["review_result"],
            )

        if query == data_extractor.REDACTION_DECISION_QUERY:
            return SimpleNamespace(
                fetchone=lambda: snapshot["redaction_decisions"],
            )

        if query == data_extractor.REDACTION_RUN_QUERY:
            return SimpleNamespace(
                fetchall=lambda: snapshot["redaction_runs"],
            )

        raise AssertionError("Unexpected extraction query")

    connection.execute.side_effect = execute

    result = data_extractor.fetch_document_snapshot(
        connection,
        document["document_id"],
    )

    if eligible:
        assert result is not None
        assert result["document"]["status"] == status
        assert (
            result["document"]["processing_completed_at"]
            == completed_at
        )
        assert len(queries) == 4
    else:
        assert result is None
        assert queries == [data_extractor.DOCUMENT_QUERY]


def test_legacy_document_preserves_unknown_completion_timestamp(
    writer,
    snapshot,
):
    legacy = deepcopy(snapshot)

    legacy["document"]["processing_completed_at"] = None

    legacy["review_result"].update({
        "page_text": None,
        "justice_redact_commit_sha": None,
        "model_configuration": None,
    })

    entry = data_extractor.publish_document(
        writer,
        legacy,
    )

    metadata = writer.client.read_json(
        entry["processing_metadata"]["key"]
    )

    state = writer.client.read_json(
        entry["document_state"]["key"]
    )

    assert entry["processing_completed_at"] is None
    assert metadata["processing_completed_at"] is None
    assert state["document"]["processing_completed_at"] is None

    assert metadata["justice_redact_commit_sha"] is None
    assert metadata["model_configuration"] is None


def test_redaction_integrity_failure_is_exported_as_safe_error_code():
    metadata = data_extractor.safe_error_metadata({
        "status": "failed",
        "error_message": "REDACTION_INTEGRITY_FAILED",
    })

    assert "error_message" not in metadata
    assert metadata["error_recorded"] is True
    assert metadata["error_code"] == "REDACTION_INTEGRITY_FAILED"
