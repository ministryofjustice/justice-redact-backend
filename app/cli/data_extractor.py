from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import boto3
import psycopg
from botocore.credentials import RefreshableCredentials
from botocore.exceptions import ClientError
from botocore.session import get_session
from psycopg.rows import dict_row


EXPORT_PREFIX = "justice-redact-rds"
EXTRACTION_LOCK_ID = 1246905427

# These workflow states establish that document processing succeeded.
# A completion timestamp alone cannot establish successful processing:
# historical failed attempts can also have completion timestamps.
EXTRACTABLE_DOCUMENT_STATUSES = frozenset({
    "ready_for_review",
    "applying_redactions",
    "redaction_complete",
    "redaction_failed",
})

KNOWN_ERROR_CODES = {
    "UNSUPPORTED_PDF_CONTENT",
    "REVIEW_CONTENT_INCOMPLETE",
    "DOCUMENT_PROCESSING_FAILED",
    "REDACTION_PROCESSING_FAILED",
    "REDACTION_INTEGRITY_FAILED",
    "JUSTICE_REDACT_COMMIT_UNAVAILABLE",
}


CANDIDATE_DOCUMENTS_QUERY = """
    SELECT document_id
    FROM documents
    WHERE status IN (
        'ready_for_review',
        'applying_redactions',
        'redaction_complete',
        'redaction_failed'
    )
      AND data_revision > extracted_revision
    ORDER BY document_id
"""


DOCUMENT_QUERY = """
    SELECT
        document_id,
        filename,
        status,
        document_type,
        warning_reason,
        warning_acknowledged_at,
        abandoned_at,
        processing_job_id,
        processing_progress,
        processing_attempt_count,
        subject_name,
        subject_prison_number,
        other_phrases,
        current_redaction_run_id,
        created_at,
        updated_at,
        processing_started_at,
        processing_completed_at,
        ready_notification_sent_at,
        redaction_started_at,
        redaction_completed_at,
        error_message,
        data_revision,
        extracted_revision
    FROM documents
    WHERE document_id = %(document_id)s
"""


REVIEW_RESULT_QUERY = """
    SELECT
        document_id,
        review_json,
        page_text,
        justice_redact_commit_sha,
        model_configuration
    FROM review_results
    WHERE document_id = %(document_id)s
"""


REDACTION_DECISION_QUERY = """
    SELECT
        document_id,
        decisions_json,
        revision,
        updated_at
    FROM redaction_decisions
    WHERE document_id = %(document_id)s
"""


REDACTION_RUN_QUERY = """
    SELECT
        run_id,
        document_id,
        review_revision,
        export_version,
        status,
        processing_progress,
        decisions_snapshot,
        attempt_count,
        page_counts,
        error_message,
        created_at,
        started_at,
        completed_at,
        cancelled_at
    FROM redaction_runs
    WHERE document_id = %(document_id)s
    ORDER BY created_at, run_id
"""


def get_required_env(name: str) -> str:
    value = os.getenv(name)

    if not value:
        raise ValueError(f"EXTRACTOR_MISSING_ENV_{name}")

    return value


def assume_role_metadata(sts_client, role_arn: str) -> dict[str, str]:
    credentials = sts_client.assume_role(
        RoleArn=role_arn,
        RoleSessionName="justice-redact-data-extractor",
    )["Credentials"]

    return {
        "access_key": credentials["AccessKeyId"],
        "secret_key": credentials["SecretAccessKey"],
        "token": credentials["SessionToken"],
        "expiry_time": credentials["Expiration"].isoformat(),
    }


def build_s3_client(*, role_arn: str, region: str):
    sts_client = boto3.client("sts", region_name=region)

    def refresh_credentials():
        return assume_role_metadata(sts_client, role_arn)

    credentials = RefreshableCredentials.create_from_metadata(
        metadata=refresh_credentials(),
        refresh_using=refresh_credentials,
        method="sts-assume-role",
    )

    session = get_session()
    session._credentials = credentials
    session.set_config_variable("region", region)

    return boto3.Session(botocore_session=session).client(
        "s3",
        region_name=region,
    )


def parse_s3_destination(destination: str) -> tuple[str, str]:
    if not destination.startswith("s3://"):
        raise ValueError("EXTRACTOR_INVALID_S3_DESTINATION")

    bucket, _, prefix = destination[5:].partition("/")

    if not bucket:
        raise ValueError("EXTRACTOR_INVALID_S3_BUCKET")

    prefix = prefix.strip("/")

    return bucket, (
        f"{prefix}/{EXPORT_PREFIX}" if prefix else EXPORT_PREFIX
    )


def safe_segment(value: str) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", value)
    ):
        raise ValueError("EXTRACTOR_INVALID_IDENTIFIER")

    return value


def json_default(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("EXTRACTOR_NAIVE_TIMESTAMP")

        return value.astimezone(timezone.utc).isoformat()

    if isinstance(value, date):
        return value.isoformat()

    if isinstance(value, (UUID, Decimal)):
        return str(value)

    raise TypeError("EXTRACTOR_UNSUPPORTED_JSON_VALUE")


def serialise_row(row) -> bytes:
    return json.dumps(
        row,
        default=json_default,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def content_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def safe_error_metadata(row: dict) -> dict:
    result = dict(row)
    message = result.pop("error_message", None)

    result["error_recorded"] = message is not None
    result["error_code"] = (
        message
        if isinstance(message, str) and message in KNOWN_ERROR_CODES
        else None
    )

    return result


class S3Writer:
    """Publish immutable JSON objects with deterministic content identity."""

    def __init__(self, client, bucket: str, prefix: str):
        self.client = client
        self.bucket = bucket
        self.prefix = prefix

    def _head(self, key: str):
        try:
            return self.client.head_object(
                Bucket=self.bucket,
                Key=key,
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            status = exc.response.get(
                "ResponseMetadata", {}
            ).get("HTTPStatusCode")

            if code in {"404", "NoSuchKey", "NotFound"} or status == 404:
                return None

            raise

    def _existing_record(self, key, head, digest):
        if head.get("Metadata", {}).get("sha256") != digest:
            raise RuntimeError("EXTRACTOR_S3_CONTENT_MISMATCH")

        return {
            "key": key,
            "sha256": digest,
            "size_bytes": head["ContentLength"],
        }

    def write_json(self, relative_key: str, payload) -> dict:
        key = f"{self.prefix}/{relative_key}"

        raw = serialise_row(payload)
        digest = content_hash(raw)

        existing = self._head(key)

        if existing is not None:
            return self._existing_record(key, existing, digest)

        compressed = key.endswith(".gz")
        body = gzip.compress(raw, mtime=0) if compressed else raw

        arguments = {
            "Bucket": self.bucket,
            "Key": key,
            "Body": body,
            "ContentType": "application/json",
            "Metadata": {"sha256": digest},
            "IfNoneMatch": "*",
        }

        if compressed:
            arguments["ContentEncoding"] = "gzip"

        try:
            self.client.put_object(**arguments)

        except ClientError as exc:
            status = exc.response.get(
                "ResponseMetadata", {}
            ).get("HTTPStatusCode")

            if status != 412:
                raise

            existing = self._head(key)

            if existing is None:
                raise RuntimeError(
                    "EXTRACTOR_S3_WRITE_CONFLICT"
                ) from None

            return self._existing_record(key, existing, digest)

        return {
            "key": key,
            "sha256": digest,
            "size_bytes": len(body),
        }


def fetch_candidate_document_ids(connection) -> list[str]:
    return [
        row["document_id"]
        for row in connection.execute(
            CANDIDATE_DOCUMENTS_QUERY
        ).fetchall()
    ]


def fetch_document_snapshot(connection, document_id: str):
    parameters = {"document_id": document_id}

    # All four records must represent the same database state.
    # The transaction ends before any S3 network operations occur.
    with connection.transaction():
        connection.execute(
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ READ ONLY"
        )

        document = connection.execute(
            DOCUMENT_QUERY,
            parameters,
        ).fetchone()

        if (
            document is None
            or document["status"] not in EXTRACTABLE_DOCUMENT_STATUSES
            or document["data_revision"]
                <= document["extracted_revision"]
        ):
            return None

        return {
            "document": document,
            "review_result": connection.execute(
                REVIEW_RESULT_QUERY,
                parameters,
            ).fetchone(),
            "redaction_decisions": connection.execute(
                REDACTION_DECISION_QUERY,
                parameters,
            ).fetchone(),
            "redaction_runs": connection.execute(
                REDACTION_RUN_QUERY,
                parameters,
            ).fetchall(),
        }


def publish_processing(writer, document, review_result, root):
    if review_result is None:
        raise RuntimeError("EXTRACTOR_MISSING_REVIEW_RESULT")

    review = review_result["review_json"]

    if not isinstance(review, dict):
        raise RuntimeError("EXTRACTOR_INVALID_REVIEW_RESULT")

    document_id = document["document_id"]

    page_text = review_result["page_text"]
    findings = review.get("findings")
    configuration = review_result["model_configuration"]
    commit_sha = review_result["justice_redact_commit_sha"]
    legacy_pages = review.get("pages")
    summary = review.get("summary")

    if configuration is not None and not isinstance(configuration, dict):
        raise RuntimeError("EXTRACTOR_INVALID_MODEL_CONFIGURATION")

    if commit_sha is not None and (
        not isinstance(commit_sha, str)
        or not re.fullmatch(r"[0-9a-f]{40}", commit_sha)
    ):
        raise RuntimeError("EXTRACTOR_INVALID_MODEL_COMMIT")

    artifacts = {}

    if page_text is not None:
        if not isinstance(page_text, list):
            raise RuntimeError("EXTRACTOR_INVALID_PAGE_TEXT")

        if any(
            not isinstance(page, dict)
            or page.get("page_number") != expected
            for expected, page in enumerate(page_text, start=1)
        ):
            raise RuntimeError("EXTRACTOR_INVALID_PAGE_SEQUENCE")

        if isinstance(summary, dict):
            total_pages = summary.get("totalPages")

            if isinstance(total_pages, int) and len(page_text) != total_pages:
                raise RuntimeError("EXTRACTOR_PAGE_COUNT_MISMATCH")

        artifacts["page_text"] = writer.write_json(
            f"{root}/processing/page_text.json.gz",
            {
                "document_id": document_id,
                "pages": page_text,
            },
        )

    if findings is not None:
        artifacts["ai_findings"] = writer.write_json(
            f"{root}/processing/ai_findings.json.gz",
            {
                "document_id": document_id,
                "findings": findings,
            },
        )

    # Some historical records contain structured review pages in RDS.
    # Retain them without claiming that they are original PDF text.
    if legacy_pages:
        artifacts["legacy_review_pages"] = writer.write_json(
            f"{root}/processing/legacy_review_pages.json.gz",
            {
                "document_id": document_id,
                "pages": legacy_pages,
            },
        )

    metadata = {
        "document_id": document_id,
        "filename": review.get("filename") or document["filename"],
        "document_type": (
            (configuration or {}).get("document_type")
            or document["document_type"]
        ),
        "effective_document_type": (
            (configuration or {}).get("effective_document_type")
        ),
        "processing_job_id": document["processing_job_id"],
        "created_at": document["created_at"],
        "processing_started_at": document["processing_started_at"],
        "processing_completed_at": document["processing_completed_at"],
        "processing_attempt_count": document["processing_attempt_count"],
        "subject_details": review.get("subjectDetails"),
        "summary": summary,
        "review_status": review.get("status"),
        "justice_redact_commit_sha": commit_sha,
        "model_configuration": configuration,
        "data_availability": {
            "page_text": page_text is not None,
            "ai_findings": isinstance(findings, list),
            "model_configuration": configuration is not None,
            "justice_redact_commit_sha": commit_sha is not None,
            "legacy_review_pages": bool(legacy_pages),
        },
        "artifacts": artifacts,
    }

    return writer.write_json(
        f"{root}/processing/metadata.json",
        metadata,
    )


def publish_document(writer, snapshot) -> dict:
    document = snapshot["document"]

    document_id = document["document_id"]
    root = f"documents/{safe_segment(document_id)}"

    revision = document["data_revision"]

    processing = publish_processing(
        writer,
        document,
        snapshot["review_result"],
        root,
    )

    successful_exports = []
    run_states = []

    for run in snapshot["redaction_runs"]:
        run = safe_error_metadata(run)
        version = run["export_version"]

        if run["status"] == "completed":
            if type(version) is not int or version < 1:
                raise RuntimeError(
                    "EXTRACTOR_INVALID_EXPORT_VERSION"
                )

            artifact = writer.write_json(
                f"{root}/exports/version-{version:06d}.json.gz",
                {
                    **run,
                    "processing_metadata_key": processing["key"],
                    "decision_semantics": "applied_selection_snapshot",
                },
            )

            successful_exports.append({
                "run_id": run["run_id"],
                "export_version": version,
                "completed_at": run["completed_at"],
                "artifact": artifact,
            })

            # The immutable successful export contains the full snapshot.
            # The document state only needs its metadata and reference.
            run_states.append({
                **{
                    key: value
                    for key, value in run.items()
                    if key != "decisions_snapshot"
                },
                "export_key": artifact["key"],
            })

        else:
            if version is not None:
                raise RuntimeError(
                    "EXTRACTOR_UNSUCCESSFUL_EXPORT_VERSION"
                )

            run_states.append({
                **run,
                "decision_semantics": "requested_selection_snapshot",
            })

    successful_exports.sort(
        key=lambda item: item["export_version"]
    )

    latest_export = (
        successful_exports[-1]
        if successful_exports
        else None
    )

    # Acknowledgement changes extracted_revision, not the underlying
    # analytical state. Exclude it from immutable document snapshots.
    document_state = safe_error_metadata(document)
    document_state.pop("extracted_revision", None)

    state = writer.write_json(
        f"{root}/document_state/revision-{revision:06d}.json.gz",
        {
            "document": document_state,
            "processing_metadata_key": processing["key"],
            "redaction_decisions": snapshot["redaction_decisions"],
            "redaction_runs": run_states,
            "latest_successful_export": latest_export,
        },
    )

    return {
        "document_id": document_id,
        "document_type": document["document_type"],
        "processing_completed_at": document["processing_completed_at"],
        "data_revision": revision,
        "previous_extracted_revision": document["extracted_revision"],
        "processing_metadata": processing,
        "document_state": state,
        "successful_exports": successful_exports,
        "latest_successful_export": latest_export,
    }


def acknowledge(connection, entries):
    # Acknowledge only the revision that has actually been published.
    # A newer user modification must remain pending.
    with connection.transaction():
        for entry in entries:
            result = connection.execute(
                """
                UPDATE documents
                SET extracted_revision = GREATEST(
                    extracted_revision,
                    %(revision)s
                )
                WHERE document_id = %(document_id)s
                  AND data_revision >= %(revision)s
                """,
                {
                    "document_id": entry["document_id"],
                    "revision": entry["data_revision"],
                },
            )

            if result.rowcount != 1:
                raise RuntimeError(
                    "EXTRACTOR_ACKNOWLEDGEMENT_FAILED"
                )


def error_code(exc):
    if isinstance(exc, (RuntimeError, ValueError)) and re.fullmatch(
        r"EXTRACTOR_[A-Z0-9_]+",
        str(exc),
    ):
        return str(exc)

    return None


def run_extraction(connection, writer, *, now=None):
    now = (now or datetime.now(timezone.utc)).astimezone(
        timezone.utc
    )

    lock = connection.execute(
        "SELECT pg_try_advisory_lock(%s) AS acquired",
        (EXTRACTION_LOCK_ID,),
    ).fetchone()

    if not lock["acquired"]:
        raise RuntimeError("EXTRACTOR_ALREADY_RUNNING")

    try:
        document_ids = fetch_candidate_document_ids(connection)

        print(
            f"Pending documents: {len(document_ids)}",
            flush=True,
        )

        entries = []
        failed_count = 0

        for document_id in document_ids:
            try:
                snapshot = fetch_document_snapshot(
                    connection,
                    document_id,
                )

                if snapshot is not None:
                    entries.append(
                        publish_document(writer, snapshot)
                    )

            except Exception as exc:
                failed_count += 1

                print(
                    "Document extraction failed: "
                    f"type={type(exc).__name__} "
                    f"code={error_code(exc)} "
                    f"sqlstate={getattr(exc, 'sqlstate', None)}",
                    flush=True,
                )

        extraction_id = uuid4().hex

        manifest = {
            "extraction_id": extraction_id,
            "delivery_date": now.date(),
            "extracted_at": now,
            "status": "partial" if failed_count else "complete",
            "document_count": len(entries),
            "failed_document_count": failed_count,
            "documents": entries,
        }

        # Publish the complete index of delivered objects before changing
        # any extraction acknowledgement in the source database.
        writer.write_json(
            f"daily/date={now.date().isoformat()}/"
            f"manifest-{extraction_id}.json",
            manifest,
        )

        acknowledge(connection, entries)

        print(
            "Data extraction completed: "
            f"documents={len(entries)} failures={failed_count}",
            flush=True,
        )

        if failed_count:
            raise RuntimeError(
                "EXTRACTOR_DOCUMENT_FAILURES"
            )

        return len(entries)

    finally:
        connection.execute(
            "SELECT pg_advisory_unlock(%s)",
            (EXTRACTION_LOCK_ID,),
        )


def main():
    try:
        bucket, prefix = parse_s3_destination(
            get_required_env("S3_DESTINATION")
        )

        client = build_s3_client(
            role_arn=get_required_env("AP_S3_ROLE_ARN"),
            region=os.getenv("AWS_DEFAULT_REGION", "eu-west-2"),
        )

        writer = S3Writer(client, bucket, prefix)

        with psycopg.connect(
            host=get_required_env("PGHOST"),
            dbname=get_required_env("PGDATABASE"),
            user=get_required_env("PGUSER"),
            password=get_required_env("PGPASSWORD"),
            port=5432,
            autocommit=True,
            row_factory=dict_row,
        ) as connection:
            run_extraction(connection, writer)

    except Exception as exc:
        print(
            "Data extraction failed: "
            f"type={type(exc).__name__} "
            f"code={error_code(exc)} "
            f"sqlstate={getattr(exc, 'sqlstate', None)}",
            flush=True,
        )

        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
