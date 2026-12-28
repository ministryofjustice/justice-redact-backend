"""RDS-only selection and durable batch state for evaluation delivery.

All queries explicitly select evaluation-domain fields. No authentication
tables, operational S3 asset references, or worker lease/claim tokens.
"""
from datetime import datetime, timezone
from uuid import uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.cli.evaluation_export_format import canonical_json, safe_error, legacy_review_payload
import json


# The session lock is exclusive to this CLI; it never locks application rows
# while network calls are running. ConcurrencyPolicy=Forbid is not sufficient
# for manually created jobs.
EXPORT_LOCK = 487315901273
EVENT_LIMIT = 100
STATE_LIMIT = 25

DOCUMENT_QUERY = """
    SELECT d.document_id, d.filename, d.status, d.document_type, d.subject_name,
        d.subject_prison_number, d.other_phrases, d.warning_reason,
        d.warning_acknowledged_at, d.abandoned_at, d.processing_job_id,
        d.processing_progress, d.processing_attempt_count, d.current_redaction_run_id,
        d.created_at, d.updated_at, d.processing_started_at, d.processing_completed_at,
        d.ready_notification_sent_at, d.redaction_started_at, d.redaction_completed_at,
        d.error_message, rr.processing_result_id,
        rd.revision AS current_review_revision, rd.updated_at AS review_updated_at,
        latest.run_id AS latest_successful_run_id, latest.export_version AS latest_successful_export_version
    FROM documents d
    LEFT JOIN review_results rr USING (document_id)
    LEFT JOIN redaction_decisions rd USING (document_id)
    LEFT JOIN LATERAL (
        SELECT run_id, export_version FROM redaction_runs r
        WHERE r.document_id=d.document_id AND r.status='completed'
        ORDER BY r.export_version DESC LIMIT 1
    ) latest ON TRUE
    WHERE d.document_id=%s
"""
DRAFT_QUERY = """
    SELECT document_id, processing_result_id, revision, updated_at, decisions_json
    FROM redaction_decisions WHERE document_id=%s
"""
LEGACY_REVIEW_QUERY = """
    SELECT r.document_id, d.document_type, d.processing_completed_at, r.review_json
    FROM review_results r JOIN documents d USING (document_id)
    WHERE r.document_id=%s AND r.processing_result_id IS NULL
"""
PROCESSING_QUERY = """
    SELECT processing_result_id, document_id, document_type, effective_document_type,
        justice_redact_commit_sha, processed_at, processing_started_at, processing_attempt_count,
        filename, subject_name, subject_prison_number, other_phrases, total_pages,
        total_text_items, total_findings, total_images, model_configuration, ai_findings
    FROM processing_results WHERE processing_result_id=%s
"""
PAGE_QUERY = """
    SELECT processing_result_id, page_number, page_text, source_items, detector_page_text,
        nomis_module_label, page_metadata
    FROM processing_pages WHERE processing_result_id=%s ORDER BY page_number
"""
RUN_QUERY = """
    SELECT r.run_id, r.document_id, r.processing_result_id, r.review_revision,
        r.status, r.processing_progress, r.decisions_snapshot, r.attempt_count,
        r.page_counts, r.error_message, r.created_at, r.started_at, r.completed_at,
        r.cancelled_at, r.export_version, r.previous_successful_run_id,
        p.document_type, p.effective_document_type, p.justice_redact_commit_sha
    FROM redaction_runs r
    LEFT JOIN processing_results p USING (processing_result_id)
    WHERE r.run_id=%s
"""
# Event occurrence cutoff is distinct from commit order. Never advance a
# scalar high-water mark: an earlier sequence ID may commit late.
# A run with a processing identity is eligible only with its prerequisite.
PENDING_EVENTS = """
    SELECT e.event_id FROM evaluation_events e
    WHERE e.batch_id IS NULL AND e.occurred_at < %s
        AND (e.processing_result_id IS NULL OR e.event_type='processing_published'
            OR EXISTS (
                SELECT 1 FROM evaluation_events p
                WHERE p.processing_result_id=e.processing_result_id
                    AND p.event_type='processing_published' AND p.occurred_at < %s
            ))
    ORDER BY e.event_id LIMIT %s FOR UPDATE OF e SKIP LOCKED
"""
PENDING_STATES = """
    SELECT s.document_id,s.state_kind,s.changed_at FROM evaluation_pending_states s
    WHERE s.changed_at < %s AND (s.state_kind <> 'draft' OR NOT EXISTS (
        SELECT 1 FROM redaction_decisions rd WHERE rd.document_id=s.document_id
            AND rd.processing_result_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM evaluation_events e
                LEFT JOIN evaluation_batches b ON b.batch_id=e.batch_id
                WHERE e.event_type='processing_published'
                    AND e.processing_result_id=rd.processing_result_id
                    AND (b.published_at IS NOT NULL OR e.event_id=ANY(%s::bigint[]))
            )
    ))
    ORDER BY s.changed_at,s.document_id,s.state_kind
    LIMIT %s FOR UPDATE OF s SKIP LOCKED
"""


def _one(cursor, query, params=()):
    cursor.execute(query, params)
    return cursor.fetchone()


class EvaluationStore:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        with self.connection.cursor(row_factory=dict_row) as cur:
            if not _one(cur, "SELECT pg_try_advisory_lock(%s) AS acquired", (EXPORT_LOCK,))["acquired"]:
                raise RuntimeError("EVALUATION_EXTRACTOR_ALREADY_RUNNING")

    def release(self):
        with self.connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (EXPORT_LOCK,))

    def reserve(self, *, cutoff, delivery_date, bucket, prefix):
        """Reuse any incomplete batch; otherwise atomically freeze eligible state.

        The locked dirty markers serialize with writers' transactional triggers.
        Reading the underlying rows takes no application-row lock. A concurrent
        state update either preceded the lock or leaves a new pending marker.
        """
        with self.connection.transaction():
            with self.connection.cursor(row_factory=dict_row) as cur:
                previous = _one(cur, """SELECT destination_bucket,destination_prefix
                    FROM evaluation_batches ORDER BY created_at DESC,batch_id DESC LIMIT 1""")
                if previous and (previous["destination_bucket"], previous["destination_prefix"]) != (bucket, prefix):
                    raise RuntimeError("EVALUATION_DESTINATION_CHANGED")
                existing = _one(cur, "SELECT * FROM evaluation_batches WHERE published_at IS NULL")
                if existing:
                    return existing
                cur.execute(PENDING_EVENTS, (cutoff, cutoff, EVENT_LIMIT))
                ids = [r["event_id"] for r in cur.fetchall()]
                cur.execute(PENDING_STATES, (cutoff, ids, STATE_LIMIT))
                states = cur.fetchall()
                if not ids and not states:
                    return None
                batch = {
                    "batch_id": str(uuid4()), "cutoff": cutoff, "delivery_date": delivery_date,
                    "created_at": datetime.now(timezone.utc),
                    "destination_bucket": bucket, "destination_prefix": prefix,
                    "published_at": None, "manifest_sha256": None,
                }
                cur.execute("""INSERT INTO evaluation_batches
                    (batch_id,cutoff,delivery_date,created_at,destination_bucket,destination_prefix)
                    VALUES (%(batch_id)s,%(cutoff)s,%(delivery_date)s,%(created_at)s,
                            %(destination_bucket)s,%(destination_prefix)s)""", batch)
                if ids:
                    cur.execute("UPDATE evaluation_events SET batch_id=%s WHERE event_id=ANY(%s)",
                                (batch["batch_id"], ids))
                    if cur.rowcount != len(ids):
                        raise RuntimeError("EVALUATION_EVENT_ASSIGNMENT_INCOMPLETE")
                for state in states:
                    doc, kind = state["document_id"], state["state_kind"]
                    row = self._snapshot(cur, doc, kind)
                    if row is not None:
                        cur.execute("""INSERT INTO evaluation_batch_states
                            (batch_id,document_id,state_kind,changed_at,payload) VALUES (%s,%s,%s,%s,%s)""",
                            (batch["batch_id"], doc, kind, state["changed_at"],
                             Jsonb(json.loads(canonical_json(row)))))
                    # A legacy row may have been replaced by a current review.
                    # Its former payload cannot be recovered from RDS.
                    cur.execute("""DELETE FROM evaluation_pending_states
                        WHERE document_id=%s AND state_kind=%s""", (doc, kind))
                return batch

    @staticmethod
    def _snapshot(cur, doc, kind):
        if kind == "document":
            row = _one(cur, DOCUMENT_QUERY, (doc,))
            if row is None:
                raise RuntimeError("EVALUATION_DOCUMENT_MISSING")
            return safe_error(row)
        if kind == "draft":
            row = _one(cur, DRAFT_QUERY, (doc,))
            if row is None:
                raise RuntimeError("EVALUATION_DRAFT_MISSING")
            return row
        if kind == "legacy_review":
            row = _one(cur, LEGACY_REVIEW_QUERY, (doc,))
            return legacy_review_payload(row) if row else None
        raise RuntimeError("EVALUATION_UNKNOWN_STATE_KIND")

    def events(self, batch_id):
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT event_id,event_key,event_type,document_id,processing_result_id,
                run_id,occurred_at FROM evaluation_events WHERE batch_id=%s ORDER BY event_id""",
                (batch_id,))
            return cur.fetchall()

    def states(self, batch_id):
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT document_id,state_kind,changed_at FROM evaluation_batch_states
                WHERE batch_id=%s ORDER BY document_id,state_kind""", (batch_id,))
            return cur.fetchall()

    def state_payload(self, batch_id, state):
        with self.connection.cursor(row_factory=dict_row) as cur:
            row = _one(cur, """SELECT payload FROM evaluation_batch_states
                WHERE batch_id=%s AND document_id=%s AND state_kind=%s""",
                (batch_id, state["document_id"], state["state_kind"]))
            if row is None or row["payload"] is None:
                raise RuntimeError("EVALUATION_FROZEN_PAYLOAD_MISSING")
            return row["payload"]

    def processing(self, processing_id):
        with self.connection.cursor(row_factory=dict_row) as cur:
            row = _one(cur, PROCESSING_QUERY, (processing_id,))
            if not row:
                raise RuntimeError("EVALUATION_PROCESSING_RESULT_MISSING")
            return row

    def pages(self, processing_id):
        # Stream page rows in bounded fetches. The generator closes the
        # transaction on exhaustion, before the completed file is uploaded.
        with self.connection.transaction():
            with self.connection.cursor(name="evaluation_pages", row_factory=dict_row) as cur:
                cur.itersize = 16
                cur.execute(PAGE_QUERY, (processing_id,))
                yield from cur

    def run(self, run_id):
        with self.connection.cursor(row_factory=dict_row) as cur:
            row = _one(cur, RUN_QUERY, (run_id,))
            if not row:
                raise RuntimeError("EVALUATION_RUN_MISSING")
            return safe_error(row)

    def check_processing_reference(self, processing_id, batch_id):
        if processing_id is None:
            return
        with self.connection.cursor(row_factory=dict_row) as cur:
            row = _one(cur, """SELECT e.batch_id,b.published_at FROM evaluation_events e
                LEFT JOIN evaluation_batches b ON b.batch_id=e.batch_id
                WHERE e.event_type='processing_published' AND e.processing_result_id=%s""",
                (processing_id,))
            if row is None or (row["batch_id"] != batch_id and row["published_at"] is None):
                raise RuntimeError("EVALUATION_PROCESSING_DEPENDENCY_NOT_DELIVERED")

    def acknowledge(self, batch_id, digest):
        with self.connection.transaction():
            with self.connection.cursor() as cur:
                cur.execute("""UPDATE evaluation_batches SET published_at=clock_timestamp(),
                    manifest_sha256=%s WHERE batch_id=%s AND published_at IS NULL""",
                    (digest, batch_id))
                if cur.rowcount != 1:
                    raise RuntimeError("EVALUATION_BATCH_ACKNOWLEDGEMENT_FAILED")
                # Keep the identity/membership, not a second sensitive copy of
                # mutable data indefinitely.
                cur.execute("UPDATE evaluation_batch_states SET payload=NULL WHERE batch_id=%s", (batch_id,))
