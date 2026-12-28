"""Justice Redact daily RDS -> Analytical Platform evaluation dataset.

The single extractor reads only RDS and writes the evaluation dataset to the
existing configured Analytical Platform bucket and justice-redact-rds prefix.
"""
from __future__ import annotations

from datetime import datetime, time, timezone
import os
import re

import boto3
import psycopg
from botocore.credentials import RefreshableCredentials
from botocore.session import get_session
from psycopg.rows import dict_row

from app.cli.evaluation_export_format import (
    SCHEMA_VERSION, ImmutableS3, parse_destination, segment,
)
from app.cli.evaluation_export_store import EvaluationStore


DATASET_SCHEMA = {
    "schema_version": SCHEMA_VERSION,
    "dataset": "justice_redact_evaluation",
    "delivery": {
        "manifest": "daily/date=YYYY-MM-DD/<batch_id>/manifest.json",
        "date_partition": "UTC date the durable delivery batch was created",
        "cutoff": "Exclusive midnight UTC; also include all previously undelivered eligible events",
        "consumer_rule": "Only consume files referenced by committed manifests; deduplicate by event_key",
        "latest_export_rule": "Highest successful export_version for each document across manifests",
        "draft_rule": "Draft snapshots are not applied decisions or actual PDF output",
    },
    "identifiers": {
        "document_id": "Stable document identity",
        "processing_result_id": "Original successful processing job; nullable for legacy",
        "run_id": "Apply Redactions run; retries share this identity",
        "export_version": "Positive per-document ordinal, assigned only on success",
        "previous_successful_run_id": "Previous successful export, irrespective of failed attempts",
    },
    "artifacts": {
        "processing/metadata.json": "Original subject inputs, filename, selected and effective document type, "
        "pinned Git commit, processing times and attempts, page/text/finding/image totals, completeness",
        "processing/model_configuration.json": "Effective policies, allow lists, model settings, detection window limits",
        "processing/pages.jsonl.gz": "One record per original PDF page; exact PDF text layer, detector text, "
        "source item/cell mappings, NOMIS module and optional page/image inventory",
        "processing/ai_findings.jsonl.gz": "One record per original postprocessed AI suggestion, with original finding DTO",
        "document_state/<batch_id>.json": "Latest retained document workflow state, subject inputs, warning, "
        "progress, timings, failure category, draft revision and latest successful export",
        "reviews/<processing_result_id_or_legacy>/revision-N/<batch_id>.json": "Frozen latest changed draft and counters",
        "exports/version-N/export.json": "Successful Apply run with original provenance and previous run",
        "exports/version-N/decisions.jsonl.gz": "Every frozen applied decision (including page and image decisions)",
        "runs/<run_id>/run.json": "Terminal failed or cancelled Apply run metadata",
        "runs/<run_id>/decisions.jsonl.gz": "Frozen requested decisions, not evidence of successful redaction",
        "legacy_reviews/<batch_id>/metadata.json": "Retained old review metadata; provenance and exact page text unknown",
        "legacy_reviews/<batch_id>/ai_findings.jsonl.gz": "Retained AI findings (if present)",
        "legacy_reviews/<batch_id>/review_pages.jsonl.gz": "Retained old structured review pages (if present), not PDF text",
    },
    "conventions": {
        "timestamps": "UTC ISO-8601 instants; original missing timestamps remain null",
        "page_number": "Original one-based PDF page",
        "detector_offsets": "Zero-based Unicode code points, end exclusive",
        "vetter_offsets": "Original saved frontend/backend ranges; not silently converted to Python offsets",
        "payloads": "Original finding and decision DTOs nested under finding/decision; keep all fields and array order",
        "text": "Extracted PDF text layer, not OCR; empty strings for blank pages",
        "image_inventory": "Identifiers, original bounds and page dimensions; no preview bytes or PDF",
        "failure_messages": "Known stable error categories only; other historic strings withheld",
        "legacy": "Never infer model SHA, policy or processing association; distinguish unknown from empty",
        "evaluation_limits": "AI findings are final postprocessed suggestions; manual decisions are redaction selections, "
        "not explicit per-finding ground-truth labels or pixel-level output audits",
    },
}


def _document_root(document_id):
    return f"documents/{segment(document_id)}"


def _processing_root(document_id, processing_id):
    return f"{_document_root(document_id)}/processing/{segment(processing_id)}"


def _processing_ref(writer, doc, pid):
    return writer.key(f"{_processing_root(doc, pid)}/metadata.json") if pid else None


def _base(row):
    return {"schema_version": SCHEMA_VERSION, **row}


def publish_processing(store, writer, event):
    pid, doc = event["processing_result_id"], event["document_id"]
    row = store.processing(pid)
    if row["document_id"] != doc or row["processing_result_id"] != pid:
        raise RuntimeError("EVALUATION_PROCESSING_IDENTITY_MISMATCH")
    root = _processing_root(doc, pid)
    config = row.pop("model_configuration")
    findings = row.pop("ai_findings")
    if not isinstance(config, dict) or not isinstance(findings, list):
        raise ValueError("EVALUATION_PROCESSING_PAYLOAD_INVALID")
    if len(findings) != row["total_findings"] or row["total_pages"] < 1:
        raise ValueError("EVALUATION_PROCESSING_COUNTS_INVALID")
    counts = {"pages_with_image_inventory": 0, "inventory_images": 0}

    def pages():
        iterator = store.pages(pid)
        try:
            for expected, page in enumerate(iterator, start=1):
                if page["processing_result_id"] != pid or page["page_number"] != expected:
                    raise ValueError("EVALUATION_PAGE_SEQUENCE_INVALID")
                if page["page_metadata"] is not None:
                    counts["pages_with_image_inventory"] += 1
                    counts["inventory_images"] += len(page["page_metadata"]["images"])
                yield _base({"document_id": doc, **page})
        finally:
            iterator.close()

    page_file = writer.jsonl(f"{root}/pages.jsonl.gz", pages(), expected_count=row["total_pages"])
    if counts["pages_with_image_inventory"] == row["total_pages"] and counts["inventory_images"] != row["total_images"]:
        raise ValueError("EVALUATION_IMAGE_COUNT_MISMATCH")
    finding_file = writer.jsonl(
        f"{root}/ai_findings.jsonl.gz",
        (_base({"document_id": doc, "processing_result_id": pid,
                "finding_index": i, "finding": finding})
         for i, finding in enumerate(findings)),
        expected_count=row["total_findings"],
    )
    configuration = writer.json(f"{root}/model_configuration.json", _base({
        "document_id": doc, "processing_result_id": pid, "model_configuration": config,
    }))
    metadata = writer.json(f"{root}/metadata.json", _base({
        **row, **counts, "data_availability": "captured_processing_result",
        "original_pdf_page_text_available": True,
        "processing_provenance_available": True,
        "artifacts": {"pages": page_file, "ai_findings": finding_file, "model_configuration": configuration},
    }))
    return {"objects": [metadata, configuration, page_file, finding_file],
            "total_pages": row["total_pages"], "total_findings": row["total_findings"],
            "document_type": row["document_type"], "effective_document_type": row["effective_document_type"],
            "justice_redact_commit_sha": row["justice_redact_commit_sha"]}


def _decision_collection(snapshot, legacy):
    # Current snapshots are dicts, including the imageAreaCounters metadata.
    # Some old shapes may not expose a decisions list. Preserve the retained
    # value and explicitly mark it unavailable rather than claiming zero.
    if isinstance(snapshot, dict) and isinstance(snapshot.get("decisions"), list):
        return snapshot["decisions"], {k: v for k, v in snapshot.items() if k != "decisions"}, True
    if not legacy:
        raise ValueError("EVALUATION_DECISION_SNAPSHOT_INVALID")
    if isinstance(snapshot, list):
        return snapshot, {}, True
    return [], {"unparsed_legacy_snapshot": snapshot}, False


def publish_run(store, writer, event, batch_id):
    run = store.run(event["run_id"])
    doc, pid = event["document_id"], event["processing_result_id"]
    if run["document_id"] != doc or run["processing_result_id"] != pid or run["run_id"] != event["run_id"]:
        raise RuntimeError("EVALUATION_RUN_IDENTITY_MISMATCH")
    completed = event["event_type"] == "export_completed"
    expected_status = {"export_completed": "completed", "apply_failed": "failed",
                       "apply_cancelled": "cancelled"}[event["event_type"]]
    if run["status"] != expected_status:
        raise RuntimeError("EVALUATION_RUN_STATUS_MISMATCH")
    store.check_processing_reference(pid, batch_id)
    version = run["export_version"]
    if completed:
        if type(version) is not int or version < 1:
            raise ValueError("EVALUATION_EXPORT_VERSION_INVALID")
        root = f"{_document_root(doc)}/exports/version-{version:06d}"
        meta_name = "export.json"
    else:
        if version is not None:
            raise ValueError("EVALUATION_NON_SUCCESSFUL_VERSION")
        root = f"{_document_root(doc)}/runs/{segment(run['run_id'])}"
        meta_name = "run.json"
    snapshot = run.pop("decisions_snapshot")
    decisions, envelope, available = _decision_collection(snapshot, pid is None)
    decision_file = writer.jsonl(
        f"{root}/decisions.jsonl.gz",
        (_base({"document_id": doc, "processing_result_id": pid,
                "run_id": run["run_id"], "export_version": version,
                "decision_index": i, "decision": decision})
         for i, decision in enumerate(decisions)),
    )
    page_counts = run["page_counts"]
    has_content_redactions = page_counts.get("hasContentRedactions") if isinstance(page_counts, dict) else None
    terminal_timestamp = run["cancelled_at"] if expected_status == "cancelled" else run["completed_at"]
    metadata = writer.json(f"{root}/{meta_name}", _base({
        **run, "data_availability": "captured_processing_result" if pid else "legacy_rds_only",
        "processing_provenance_available": pid is not None,
        "processing_metadata_key": _processing_ref(writer, doc, pid),
        "export_type": ("first_export" if version == 1 else "re_export") if completed else None,
        "has_content_redactions": has_content_redactions,
        "decisions_available": available,
        "decision_count": len(decisions) if available else None,
        "decisions_snapshot_metadata": envelope,
        "decision_semantics": "applied_selection_snapshot" if completed else "requested_selection_snapshot",
        "terminal_timestamp_available": terminal_timestamp is not None,
        "artifacts": {"decisions": decision_file},
    }))
    return {"objects": [metadata, decision_file], "status": run["status"],
            "export_version": version, "review_revision": run["review_revision"],
            "previous_successful_run_id": run["previous_successful_run_id"],
            "document_type": run["document_type"], "effective_document_type": run["effective_document_type"],
            "justice_redact_commit_sha": run["justice_redact_commit_sha"],
            "terminal_timestamp_available": terminal_timestamp is not None,
            "decision_count": len(decisions) if available else None}


def publish_state(store, writer, batch, state):
    doc, kind, bid = state["document_id"], state["state_kind"], batch["batch_id"]
    payload = store.state_payload(bid, state)
    if payload["document_id"] != doc:
        raise RuntimeError("EVALUATION_STATE_IDENTITY_MISMATCH")
    root = _document_root(doc)
    base = {"schema_version": SCHEMA_VERSION, "snapshot_id": bid,
            "changed_at": state["changed_at"], "captured_for_batch_at": batch["created_at"]}
    if kind == "document":
        objects = [writer.json(f"{root}/document_state/{segment(bid)}.json", {**base, **payload})]
    elif kind == "draft":
        pid = payload["processing_result_id"]
        # A revision is descriptive; batch identity avoids overwriting the
        # same legacy revision when an old writer changes its payload.
        revision = payload["revision"]
        if type(revision) is not int or revision < 0:
            raise ValueError("EVALUATION_REVISION_INVALID")
        store.check_processing_reference(pid, bid)
        processing_segment = segment(pid) if pid else "legacy"
        objects = [writer.json(
            f"{root}/reviews/{processing_segment}/revision-{revision:06d}/{segment(bid)}.json",
            {**base, **payload, "decision_semantics": "current_draft", "processing_provenance_available": pid is not None},
        )]
    elif kind == "legacy_review":
        legacy_root = f"{root}/legacy_reviews/{segment(bid)}"
        findings = payload.pop("findings")
        pages = payload.pop("review_pages")
        objects = []
        if isinstance(findings, list):
            objects.append(writer.jsonl(
                f"{legacy_root}/ai_findings.jsonl.gz",
                (_base({"document_id": doc, "processing_result_id": None, "finding_index": i,
                        "finding": finding}) for i, finding in enumerate(findings)),
            ))
        elif findings is not None:
            payload["unparsed_legacy_findings"] = findings
        if pages:
            objects.append(writer.jsonl(
                f"{legacy_root}/review_pages.jsonl.gz",
                (_base({"document_id": doc, "processing_result_id": None, "review_page": page}) for page in pages),
            ))
        objects.insert(0, writer.json(f"{legacy_root}/metadata.json", {
            **base, **payload, "findings_available": isinstance(findings, list),
            "review_pages_available": bool(pages), "artifacts": objects.copy(),
        }))
    else:
        raise RuntimeError("EVALUATION_UNKNOWN_STATE_KIND")
    return {"event_type": f"{kind}_snapshot", "event_key": f"state:{bid}:{kind}:{doc}",
            "document_id": doc, "occurred_at": state["changed_at"],
            "processing_result_id": payload.get("processing_result_id"),
            "objects": objects}


def publish_batch(store, writer, batch, schema_record):
    events = []
    latest = {}
    bid = batch["batch_id"]
    for event in store.events(bid):
        if event["event_type"] == "processing_published":
            details = publish_processing(store, writer, event)
        else:
            details = publish_run(store, writer, event, bid)
        entry = {**event, **details}
        events.append(entry)
        version = entry.get("export_version")
        if entry["event_type"] == "export_completed" and (
            entry["document_id"] not in latest or version > latest[entry["document_id"]]["export_version"]
        ):
            latest[entry["document_id"]] = {
                "document_id": entry["document_id"], "run_id": entry["run_id"],
                "export_version": version, "event_key": entry["event_key"],
            }
    for state in store.states(bid):
        events.append(publish_state(store, writer, batch, state))
    manifest = _base({
        "batch_id": bid, "delivery_date": batch["delivery_date"], "cutoff_exclusive": batch["cutoff"],
        "batch_created_at": batch["created_at"], "schema": schema_record,
        "events": events, "event_count": len(events),
        "latest_successful_exports_in_batch": [latest[doc] for doc in sorted(latest)],
    })
    manifest_record = writer.json(f"daily/date={batch['delivery_date']}/{segment(bid)}/manifest.json", manifest)
    # A crash here leaves the same batch pending; conditional S3 writes verify
    # existing content and the deterministic manifest before acknowledging.
    store.acknowledge(bid, manifest_record["sha256"])
    return len(events)


def get_required_env(name: str) -> str:
    value = os.getenv(name)

    if not value:
        raise ValueError(f"EVALUATION_MISSING_ENV_{name}")

    return value


def assume_role_metadata(
    sts_client,
    role_arn: str,
) -> dict[str, str]:
    assumed_role = sts_client.assume_role(
        RoleArn=role_arn,
        RoleSessionName="justice-redact-data-extractor",
    )

    credentials = assumed_role["Credentials"]

    return {
        "access_key": credentials["AccessKeyId"],
        "secret_key": credentials["SecretAccessKey"],
        "token": credentials["SessionToken"],
        "expiry_time": credentials["Expiration"].isoformat(),
    }


def build_s3_client(
    *,
    role_arn: str,
    region: str,
):
    sts_client = boto3.client(
        "sts",
        region_name=region,
    )

    def refresh_credentials() -> dict[str, str]:
        return assume_role_metadata(
            sts_client=sts_client,
            role_arn=role_arn,
        )

    refreshable_credentials = RefreshableCredentials.create_from_metadata(
        metadata=refresh_credentials(),
        refresh_using=refresh_credentials,
        method="sts-assume-role",
    )

    botocore_session = get_session()
    botocore_session._credentials = refreshable_credentials
    botocore_session.set_config_variable(
        "region",
        region,
    )

    return boto3.Session(
        botocore_session=botocore_session,
    ).client(
        "s3",
        region_name=region,
    )


def run_extraction(store, writer, *, now=None):
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
    store.acquire()
    try:
        schema_record = None
        batches = events = 0
        while batch := store.reserve(cutoff=cutoff, delivery_date=now.date(),
                                     bucket=writer.bucket, prefix=writer.prefix):
            if schema_record is None:
                schema_record = writer.json("schema.json", DATASET_SCHEMA)
            events += publish_batch(store, writer, batch, schema_record)
            batches += 1
        print(f"Evaluation delivery completed: batches={batches} events={events}", flush=True)
        return batches, events
    finally:
        store.release()


def main():
    try:
        bucket, prefix = parse_destination(get_required_env("S3_DESTINATION"))
        role = get_required_env("AP_S3_ROLE_ARN")
        region = os.getenv("AWS_DEFAULT_REGION", "eu-west-2")
        client = build_s3_client(role_arn=role, region=region)
        with psycopg.connect(
            host=get_required_env("PGHOST"),
            dbname=get_required_env("PGDATABASE"),
            user=get_required_env("PGUSER"),
            password=get_required_env("PGPASSWORD"),
            port=5432, autocommit=True, row_factory=dict_row,
        ) as connection:
            run_extraction(EvaluationStore(connection), ImmutableS3(
                client, bucket, prefix, temp_dir=os.getenv("EVALUATION_TEMP_DIR"),
            ))
    except Exception as exc:
        # Neither exception repr nor SQL params/S3 response bodies belong in logs.
        code = str(exc) if isinstance(exc, (ValueError, RuntimeError)) and re.fullmatch(
            r"EVALUATION_[A-Z0-9_]+", str(exc)
        ) else None
        print(f"Evaluation delivery failed: type={type(exc).__name__} code={code} "
              f"sqlstate={getattr(exc, 'sqlstate', None)}", flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
