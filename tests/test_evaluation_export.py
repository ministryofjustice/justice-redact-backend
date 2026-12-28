from copy import deepcopy
from datetime import date, datetime, timezone
from io import BytesIO
import base64
import gzip
import hashlib
import json

import pytest
from botocore.exceptions import ClientError

from app.cli import data_extractor as extractor
from app.cli.evaluation_export_format import ImmutableS3, legacy_review_payload, parse_destination, safe_error

NOW = datetime(2026, 12, 28, 1, tzinfo=timezone.utc)
ROOT = "justice-redact-rds"
DOC = "doc-1"
PID = "processing-1"
SHA = "a" * 40


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.puts = []
        self.fail_once = None

    def put_object(self, **kwargs):
        key = kwargs["Key"]
        assert kwargs["Bucket"] == "ap-test"
        assert kwargs["IfNoneMatch"] == "*"
        body = kwargs["Body"].read()
        assert len(body) == kwargs["ContentLength"]
        assert base64.b64encode(hashlib.sha256(body).digest()).decode() == kwargs["ChecksumSHA256"]
        if self.fail_once and key.endswith(self.fail_once):
            self.fail_once = None
            raise RuntimeError("injected_upload_failure")
        if key in self.objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
        self.objects[key] = body
        self.puts.append(key)

    def get_object(self, **kwargs):
        return {"Body": BytesIO(self.objects[kwargs["Key"]])}

    def json(self, path):
        return json.loads(self.objects[f"{ROOT}/{path}"])

    def jsonl(self, path):
        return [json.loads(line) for line in gzip.decompress(self.objects[f"{ROOT}/{path}"]).splitlines()]


def fake_event(n, kind, run_id=None, pid=PID, doc=DOC):
    return {"event_id": n, "event_key": f"event-{n}", "event_type": kind,
            "document_id": doc, "run_id": run_id, "processing_result_id": pid,
            "occurred_at": datetime(2026, 12, 26, 12, tzinfo=timezone.utc)}


def fake_run(version, run_id, status="completed", *, pid=PID, doc=DOC):
    return {
        "run_id": run_id, "document_id": doc, "processing_result_id": pid,
        "document_type": "dps_multi" if pid else None,
        "effective_document_type": "dps_multi" if pid else None,
        "justice_redact_commit_sha": SHA if pid else None,
        "status": status, "export_version": version,
        "previous_successful_run_id": "run-1" if version == 2 else None,
        "review_revision": 7 if version == 2 else 2, "processing_progress": 100,
        "attempt_count": 2, "page_counts": {"original": 2, "redacted": 1, "exempt": 1,
                                           "deleted": 0, "hasContentRedactions": True} if version else None,
        "created_at": NOW, "started_at": NOW, "completed_at": NOW if status != "cancelled" else None,
        "cancelled_at": NOW if status == "cancelled" else None, "error_message": None,
        "error_message_withheld": False,
        "decisions_snapshot": {
            "documentId": doc, "imageAreaCounters": {"image-1": 5},
            "decisions": [
                {"kind": "text", "pageNumber": 1, "itemId": "item-1", "start": 0, "end": 4,
                 "text": "Café", "action": "redact", "source": "manual", "redactionGroupId": "group-1"},
                {"kind": "table_cell", "pageNumber": 1, "tableId": "table-1", "cellId": "cell-1",
                 "start": 0, "end": 4, "text": "Test", "action": "redact", "source": "manual"},
                {"kind": "image", "pageNumber": 1, "imageId": "image-2", "action": "redact", "source": "manual"},
                {"kind": "image_area", "pageNumber": 1, "imageId": "image-1", "areaId": "area-1",
                 "areaNumber": 1, "rect": {"x0": -.02, "y0": 0, "x1": .4, "y1": .5,
                                           "drawnWidth": 200, "drawnHeight": 200},
                 "action": "redact", "source": "manual"},
                {"kind": "page", "pageNumber": 2, "action": "exempt", "source": "manual"},
            ],
        },
    }


class FakeStore:
    def __init__(self):
        self.batch = {
            "batch_id": "batch-1", "delivery_date": date(2026, 12, 28),
            "cutoff": NOW.replace(hour=0), "created_at": NOW,
            "destination_bucket": "ap-test", "destination_prefix": ROOT,
        }
        self.event_rows = [fake_event(1, "processing_published"), fake_event(2, "export_completed", "run-1"),
                           fake_event(3, "apply_failed", "run-failed"), fake_event(4, "export_completed", "run-2"),
                           fake_event(5, "apply_cancelled", "cancelled")]
        self.runs = {"run-1": fake_run(1,"run-1"), "run-2": fake_run(2,"run-2"),
                     "run-failed": fake_run(None,"run-failed","failed"),
                     "cancelled": fake_run(None,"cancelled","cancelled")}
        self.state_rows = [
            {"document_id": DOC, "state_kind": "document", "changed_at": NOW},
            {"document_id": DOC, "state_kind": "draft", "changed_at": NOW},
        ]
        self.payloads = {
            "document": {"document_id": DOC, "processing_result_id": PID, "document_type": "dps_multi",
                         "latest_successful_export_version": 2, "current_review_revision": 8,
                         "subject_name": "Synthetic Person", "warning_reason": None,
                         "status": "ready_for_review"},
            "draft": {"document_id": DOC, "processing_result_id": PID, "revision": 8,
                      "updated_at": NOW, "decisions_json": {"decisions": []}},
        }
        self.acked = None
        self.fail_ack = False
        self.locked = False
        self.reserve_args = []

    def acquire(self):
        assert not self.locked
        self.locked = True

    def release(self):
        assert self.locked
        self.locked = False

    def reserve(self, **kwargs):
        self.reserve_args.append(kwargs)
        return self.batch if self.acked is None else None

    def acknowledge(self, batch_id, digest):
        if self.fail_ack:
            self.fail_ack = False
            raise RuntimeError("simulated_crash_before_ack")
        self.acked = batch_id, digest

    def events(self, batch): return deepcopy(self.event_rows)
    def states(self, batch): return deepcopy(self.state_rows)
    def state_payload(self, batch, state): return deepcopy(self.payloads[state["state_kind"]])
    def run(self, run_id): return deepcopy(self.runs[run_id])
    def check_processing_reference(self, pid, batch): assert pid is None or pid == PID

    def processing(self, pid):
        return {
            "processing_result_id": pid, "document_id": DOC, "document_type": "dps_multi",
            "effective_document_type": "dps_multi", "justice_redact_commit_sha": SHA,
            "subject_name": "Synthetic Person", "subject_prison_number": "A1234BC",
            "other_phrases": ["example"], "filename": "example.pdf", "processed_at": NOW,
            "processing_started_at": NOW, "processing_attempt_count": 2,
            "total_pages": 2, "total_text_items": 1, "total_findings": 1, "total_images": 2,
            "model_configuration": {"presidio": {"threshold": .5}},
            "ai_findings": [{"id": "f-1", "kind": "text", "entityType": "PERSON",
                             "entityText": "Café", "entityStart": 0, "entityEnd": 4,
                             "pageNumber": 1, "itemId": "item-1", "entityScore": .8,
                             "context": "Café example", "sectionLabel": "full_document", "decision": "pending"}],
        }

    def pages(self, pid):
        yield {"processing_result_id": pid, "page_number": 1,
               "page_text": "Café example 😀", "source_items": [{"item_id": "item-1"}],
               "detector_page_text": "Café example 😀", "nomis_module_label": None,
               "page_metadata": {"images": [{"image_id": "image-1"}, {"image_id": "image-2"}]}}
        yield {"processing_result_id": pid, "page_number": 2,
               "page_text": "", "source_items": [], "detector_page_text": "", "nomis_module_label": None,
               "page_metadata": {"images": []}}


def test_full_evaluation_delivery_and_latest_successful_version():
    s3, store = FakeS3(), FakeStore()
    assert extractor.run_extraction(store, ImmutableS3(s3,"ap-test",ROOT), now=NOW) == (1, 7)
    assert not store.locked
    assert store.reserve_args[0]["cutoff"] == NOW.replace(hour=0)
    manifest_path = "daily/date=2026-12-28/batch-1/manifest.json"
    assert s3.puts[-1] == f"{ROOT}/{manifest_path}"
    manifest = s3.json(manifest_path)
    assert manifest["event_count"] == 7
    assert manifest["latest_successful_exports_in_batch"] == [
        {"document_id": DOC, "run_id": "run-2", "export_version": 2, "event_key": "event-4"}
    ]
    assert manifest["events"][0]["occurred_at"] == "2026-12-26T12:00:00Z"
    root = f"documents/{DOC}"
    metadata = s3.json(f"{root}/processing/{PID}/metadata.json")
    assert metadata["justice_redact_commit_sha"] == SHA and metadata["processing_attempt_count"] == 2
    assert metadata["subject_prison_number"] == "A1234BC"
    assert metadata["pages_with_image_inventory"] == 2
    pages = s3.jsonl(f"{root}/processing/{PID}/pages.jsonl.gz")
    assert [p["page_text"] for p in pages] == ["Café example 😀", ""]
    findings = s3.jsonl(f"{root}/processing/{PID}/ai_findings.jsonl.gz")
    assert findings[0]["finding"]["entityScore"] == .8
    assert findings[0]["finding"]["context"] == "Café example"
    for version in (1, 2):
        v = s3.json(f"{root}/exports/version-{version:06d}/export.json")
        assert v["justice_redact_commit_sha"] == SHA
        assert v["processing_result_id"] == PID and v["has_content_redactions"]
        assert v["decisions_snapshot_metadata"]["imageAreaCounters"] == {"image-1": 5}
        decisions = s3.jsonl(f"{root}/exports/version-{version:06d}/decisions.jsonl.gz")
        assert [item["decision"] for item in decisions] == store.runs[f"run-{version}"]["decisions_snapshot"]["decisions"]
    assert s3.json(f"{root}/runs/run-failed/run.json")["export_version"] is None
    assert s3.json(f"{root}/runs/cancelled/run.json")["status"] == "cancelled"
    assert s3.json(f"{root}/reviews/{PID}/revision-000008/batch-1.json")["decisions_json"] == {"decisions": []}
    for e in manifest["events"]:
        for obj in e["objects"]:
            assert hashlib.sha256(s3.objects[obj["key"]]).hexdigest() == obj["sha256"]
    assert store.acked[1] == hashlib.sha256(s3.objects[f"{ROOT}/{manifest_path}"]).hexdigest()


def test_crash_after_manifest_reconciles_same_objects_and_batch():
    s3, store = FakeS3(), FakeStore()
    writer = ImmutableS3(s3,"ap-test",ROOT)
    store.fail_ack = True
    with pytest.raises(RuntimeError, match="simulated_crash"):
        extractor.run_extraction(store, writer, now=NOW)
    first = deepcopy(s3.objects)
    assert store.acked is None and not store.locked
    assert extractor.run_extraction(store, writer, now=NOW.replace(day=29)) == (1, 7)
    assert s3.objects == first
    assert len(s3.puts) == len(first)


def test_interrupted_upload_does_not_publish_manifest_then_retries():
    s3, store = FakeS3(), FakeStore()
    writer = ImmutableS3(s3,"ap-test",ROOT)
    s3.fail_once = "version-000002/decisions.jsonl.gz"
    with pytest.raises(RuntimeError, match="injected_upload_failure"):
        extractor.run_extraction(store, writer, now=NOW)
    assert not any(key.endswith("manifest.json") for key in s3.objects)
    assert store.acked is None
    assert extractor.run_extraction(store, writer, now=NOW) == (1, 7)


def test_immutable_object_conflict_never_overwrites():
    s3 = FakeS3()
    writer = ImmutableS3(s3,"ap-test",ROOT)
    writer.json("example.json", {"x": 1})
    with pytest.raises(RuntimeError, match="IMMUTABLE_OBJECT_CONFLICT"):
        writer.json("example.json", {"x": 2})
    assert s3.json("example.json") == {"x": 1}


def test_invalid_page_sequence_does_not_publish_manifest():
    s3, store = FakeS3(), FakeStore()
    original = store.pages
    def bad_pages(pid):
        for page in original(pid):
            yield {**page, "page_number": 1}
    store.pages = bad_pages
    with pytest.raises(ValueError, match="PAGE_SEQUENCE_INVALID"):
        extractor.run_extraction(store, ImmutableS3(s3,"ap-test",ROOT), now=NOW)
    assert store.acked is None
    assert not any(key.endswith("manifest.json") for key in s3.objects)


def test_legacy_rds_preserves_old_findings_and_pages_without_asset_links():
    s3, store = FakeS3(), FakeStore()
    store.event_rows = [fake_event(1, "export_completed", "legacy-run", pid=None, doc="legacy-doc")]
    store.runs = {"legacy-run": fake_run(1,"legacy-run",pid=None,doc="legacy-doc")}
    raw = {
        "document_id": "legacy-doc", "document_type": "nomis", "processing_completed_at": NOW,
        "review_json": {
            "documentId": "legacy-doc", "summary": {"totalPages": 1},
            "findings": [{"id": "old-finding", "entityText": "Synthetic"}],
            "processingAssets": {"claimId": "secret-claim", "key": "some-operational-key"},
            "pages": [{"pageNumber": 1, "textItems": [{"itemId": "old-text", "text": "Synthetic"}],
                       "images": [{"imageId": "old-image", "imageUrl": "secret-url", "bbox": {"x0": 1}}]}],
        },
    }
    store.state_rows = [{"document_id": "legacy-doc", "state_kind": "legacy_review", "changed_at": NOW}]
    store.payloads = {"legacy_review": legacy_review_payload(raw)}
    assert extractor.run_extraction(store, ImmutableS3(s3,"ap-test",ROOT), now=NOW) == (1, 2)
    meta = s3.json("documents/legacy-doc/legacy_reviews/batch-1/metadata.json")
    assert meta["document_type"] == "nomis" and meta["justice_redact_commit_sha"] is None
    assert meta["effective_document_type"] is None and not meta["original_pdf_page_text_available"]
    pages = s3.jsonl("documents/legacy-doc/legacy_reviews/batch-1/review_pages.jsonl.gz")
    assert pages[0]["review_page"]["textItems"][0]["text"] == "Synthetic"
    assert "imageUrl" not in pages[0]["review_page"]["images"][0]
    run = s3.json("documents/legacy-doc/exports/version-000001/export.json")
    assert run["processing_provenance_available"] is False
    assert run["processing_result_id"] is None and run["document_type"] is None
    assert b"secret-claim" not in b"".join(s3.objects.values())


def test_schema_and_safe_destination_and_error():
    assert parse_destination("s3://alpha-app-justice-redact-dev/") == ("alpha-app-justice-redact-dev", ROOT)
    assert parse_destination("s3://bucket/path/") == ("bucket", f"path/{ROOT}")
    assert safe_error({"error_message": "unexpected sensitive exception"}) == {
        "error_message": None, "error_message_withheld": True}
    assert safe_error({"error_message": "UNSUPPORTED_PDF_CONTENT"})["error_message"] == "UNSUPPORTED_PDF_CONTENT"


def test_existing_historical_objects_are_not_overwritten_or_referenced():
    s3, store = FakeS3(), FakeStore()
    # Historical AP objects were stored directly under the document ID.
    old_key = f"{ROOT}/{DOC}/documents/snapshot-original.json"
    old_data = b'{"document_id":"doc-1","document_type":"nomis"}'
    s3.objects[old_key] = old_data
    assert extractor.run_extraction(store, ImmutableS3(s3,"ap-test",ROOT), now=NOW) == (1, 7)
    assert s3.objects[old_key] == old_data
    manifest = s3.json("daily/date=2026-12-28/batch-1/manifest.json")
    assert all(obj["key"] != old_key for event in manifest["events"] for obj in event["objects"])
    assert all(key.startswith(ROOT + "/") for key in s3.puts)
