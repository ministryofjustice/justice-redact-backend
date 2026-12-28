"""Versioned serialization, completeness labels, and immutable S3 writes."""
from contextlib import closing
from datetime import date, datetime, timezone
import base64
import gzip
import hashlib
import json
import re
import tempfile

from botocore.exceptions import ClientError

SCHEMA_VERSION = 2
EXPORT_PREFIX = "justice-redact-rds"
KNOWN_ERRORS = {
    "UNSUPPORTED_PDF_CONTENT", "REVIEW_CONTENT_INCOMPLETE",
    "Redaction processing failed", "The redaction run could not be queued",
}


def safe_error(row):
    """Keep recognised failure categories, never arbitrary exception strings."""
    row = dict(row)
    error = row.get("error_message")
    row["error_message"] = error if error in KNOWN_ERRORS else None
    row["error_message_withheld"] = error is not None and error not in KNOWN_ERRORS
    return row


def _json_default(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("EVALUATION_NAIVE_TIMESTAMP")
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("EVALUATION_UNSUPPORTED_JSON_TYPE")


def canonical_json(value):
    return json.dumps(value, default=_json_default, ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def parse_destination(destination):
    if not destination.startswith("s3://"):
        raise ValueError("EVALUATION_INVALID_S3_DESTINATION")
    bucket, _, supplied_prefix = destination[5:].partition("/")
    if not bucket:
        raise ValueError("EVALUATION_INVALID_S3_BUCKET")
    supplied_prefix = supplied_prefix.strip("/")
    prefix = f"{supplied_prefix}/{EXPORT_PREFIX}" if supplied_prefix else EXPORT_PREFIX
    return bucket, prefix


def segment(value):
    # Current application identifiers are UUID strings; never use filenames,
    # subject names or uncontrolled path fragments as object keys.
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}", value):
        raise ValueError("EVALUATION_INVALID_OBJECT_IDENTITY")
    return value


def _selected(obj, names):
    if not isinstance(obj, dict):
        raise ValueError("EVALUATION_INVALID_LEGACY_REVIEW_SHAPE")
    return {name: obj[name] for name in names if name in obj}


def legacy_review_payload(row):
    """Keep retained evaluation fields from old RDS review envelopes.

    Legacy reviews may contain pages. Preserve the original structured text,
    tables, positions and image IDs *already in RDS*, not operational URLs or
    image preview bytes. Never label those pages as original PDF page text.
    """
    row = dict(row)
    review = row.pop("review_json")
    if not isinstance(review, dict):
        raise ValueError("EVALUATION_INVALID_LEGACY_REVIEW_SHAPE")
    pages = []
    for page in review.get("pages") or []:
        entry = _selected(page, ("pageNumber", "pageId", "width", "height"))
        entry["textItems"] = [
            _selected(item, ("itemId", "text", "renderText", "bbox", "style", "textSpans"))
            for item in (page.get("textItems", []) or [])
        ]
        entry["tables"] = []
        for table in (page.get("tables", []) or []):
            mapped = _selected(table, ("tableId", "bbox"))
            mapped["rows"] = []
            for tr in (table.get("rows", []) or []):
                rr = _selected(tr, ("rowIndex",))
                rr["cells"] = [
                    _selected(cell, ("cellId", "tableId", "rowIndex", "colIndex", "text",
                                     "renderText", "bbox", "isHeader", "isNumeric", "textSpans"))
                    for cell in (tr.get("cells", []) or [])
                ]
                mapped["rows"].append(rr)
            entry["tables"].append(mapped)
        entry["images"] = [
            _selected(img, ("imageId", "imageRecordId", "imageNumber", "pageNumber", "bbox"))
            for img in (page.get("images", []) or [])
        ]
        pages.append(entry)
    row.update(
        review=_selected(review, ("documentId", "filename", "status", "summary", "subjectDetails")),
        findings=review.get("findings"),
        review_pages=pages,
        processing_result_id=None,
        effective_document_type=None,
        justice_redact_commit_sha=None,
        model_configuration=None,
        original_pdf_page_text_available=False,
        document_type_source="retained_document_record",
        data_availability="legacy_rds_only",
    )
    return row


class ImmutableS3:
    """Publish canonical bytes with conditional creation and content verification.

    The checksum supplied to PutObject is validated by S3. A retry may use an
    existing object only after reading and verifying its actual bytes.
    """
    def __init__(self, client, bucket, prefix, *, temp_dir=None):
        self.client = client
        self.bucket = bucket
        self.prefix = prefix.rstrip("/")
        self.temp_dir = temp_dir

    def key(self, relative):
        return f"{self.prefix}/{relative}"

    def _publish(self, relative, body, content_type, count=None, encoding=None):
        digest = hashlib.sha256()
        size = 0
        while chunk := body.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
        key = self.key(relative)
        checksum = digest.hexdigest()
        body.seek(0)
        args = {
            "Bucket": self.bucket, "Key": key, "Body": body, "ContentLength": size,
            "ContentType": content_type, "IfNoneMatch": "*",
            "ChecksumSHA256": base64.b64encode(digest.digest()).decode("ascii"),
            "Metadata": {"sha256": checksum},
        }
        if encoding:
            args["ContentEncoding"] = encoding
        try:
            self.client.put_object(**args)
        except ClientError as exc:
            # 409 is a transient write conflict, not proof of existence.
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                raise
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            with closing(response["Body"]) as existing:
                actual = hashlib.sha256()
                actual_size = 0
                while chunk := existing.read(1024 * 1024):
                    actual.update(chunk)
                    actual_size += len(chunk)
            if actual_size != size or actual.hexdigest() != checksum:
                raise RuntimeError("EVALUATION_IMMUTABLE_OBJECT_CONFLICT") from None
        record = {"key": key, "sha256": checksum, "size_bytes": size,
                  "content_type": content_type}
        if encoding:
            record["content_encoding"] = encoding
        if count is not None:
            record["record_count"] = count
        return record

    def json(self, relative, value):
        from io import BytesIO
        with BytesIO(canonical_json(value)) as body:
            return self._publish(relative, body, "application/json")

    def jsonl(self, relative, rows, *, expected_count=None):
        # Compress directly into a private temporary file; do not retain an
        # uncompressed local case-text file or load all pages in memory.
        with tempfile.TemporaryFile(dir=self.temp_dir) as body:
            count = 0
            with gzip.GzipFile(filename="", mode="wb", fileobj=body, mtime=0) as zipped:
                for row in rows:
                    zipped.write(canonical_json(row) + b"\n")
                    count += 1
            if expected_count is not None and count != expected_count:
                raise ValueError("EVALUATION_COLLECTION_COUNT_MISMATCH")
            body.seek(0)
            return self._publish(relative, body, "application/x-ndjson", count, "gzip")
