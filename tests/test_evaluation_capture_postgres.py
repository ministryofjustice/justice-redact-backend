"""Real PostgreSQL acceptance test. Explicitly opt in with a disposable local DSN.

The test uses an isolated randomly named schema in a rolled-back transaction.
Never point it at a deployed/shared database.
"""
from datetime import datetime, timezone
import importlib
import os
from types import SimpleNamespace
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.orm import sessionmaker

from app.services import evaluation_capture as capture


@pytest.fixture
def postgres(monkeypatch):
    dsn = os.environ.get("JUSTICE_REDACT_EVALUATION_TEST_DSN")
    if not dsn:
        pytest.skip("Set JUSTICE_REDACT_EVALUATION_TEST_DSN for disposable local PostgreSQL")
    url = make_url(dsn)
    if (
        url.host not in {None, "localhost", "127.0.0.1", "::1"}
        or not url.database or url.database in {"postgres", "template0", "template1"}
        or any(k in url.query for k in {"host", "hostaddr", "service"})
    ):
        pytest.fail("Use a dedicated local test database, not a shared or production database")
    engine = create_engine(url, hide_parameters=True)
    try:
        with engine.connect() as conn:
            transaction = conn.begin()
            try:
                schema = "jr_test_" + uuid4().hex
                conn.execute(text(f"CREATE SCHEMA {schema}"))
                conn.execute(text(f"SET LOCAL search_path TO {schema}"))
                # Essential pre-0013 columns, using the same types and keys
                # as the retained RDS operational tables.
                for ddl in [
                    """CREATE TABLE documents (
                        document_id varchar PRIMARY KEY, status varchar NOT NULL,
                        processing_job_id varchar, processing_claim_id varchar,
                        filename varchar NOT NULL DEFAULT 'synthetic.pdf', document_type varchar NOT NULL DEFAULT 'dps_multi',
                        subject_name text NOT NULL DEFAULT '', subject_prison_number text NOT NULL DEFAULT '',
                        other_phrases text NOT NULL DEFAULT '', warning_reason varchar, warning_acknowledged_at timestamptz,
                        abandoned_at timestamptz, processing_progress integer NOT NULL DEFAULT 0,
                        processing_attempt_count integer NOT NULL DEFAULT 0, current_redaction_run_id varchar,
                        created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
                        processing_started_at timestamptz, processing_completed_at timestamptz,
                        ready_notification_sent_at timestamptz, redaction_started_at timestamptz,
                        redaction_completed_at timestamptz, error_message text)""",
                    """CREATE TABLE review_results (
                        document_id varchar PRIMARY KEY REFERENCES documents,
                        review_json jsonb NOT NULL)""",
                    """CREATE TABLE redaction_decisions (
                        document_id varchar PRIMARY KEY REFERENCES documents,
                        revision integer NOT NULL, decisions_json jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now())""",
                    """CREATE TABLE redaction_runs (
                        run_id varchar PRIMARY KEY, document_id varchar NOT NULL REFERENCES documents,
                        status varchar NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
                        started_at timestamptz, completed_at timestamptz, cancelled_at timestamptz,
                        review_revision integer NOT NULL DEFAULT 0, processing_progress integer NOT NULL DEFAULT 0,
                        attempt_count integer NOT NULL DEFAULT 0, decisions_snapshot jsonb NOT NULL DEFAULT '{"decisions":[]}',
                        page_counts jsonb, error_message text)""",
                ]:
                    conn.execute(text(ddl))
                conn.execute(text("""INSERT INTO documents (document_id,status,processing_job_id,processing_claim_id) VALUES
                    ('doc','processing','job','claim'), ('legacy','ready_for_review',NULL,NULL)"""))
                conn.execute(text("""INSERT INTO redaction_runs
                    (run_id, document_id, status, completed_at) VALUES
                    ('legacy-1','legacy','completed','2026-01-01T00:00:00Z'),
                    ('legacy-2','legacy','completed','2026-01-02T00:00:00Z'),
                    ('legacy-failed','legacy','failed','2026-01-03T00:00:00Z')"""))
                migration = importlib.import_module("migrations.versions.0013_evaluation_capture")
                with Operations.context(MigrationContext.configure(conn)):
                    migration.upgrade()
                    conn.execute(text("""INSERT INTO review_results (document_id,review_json)
                        VALUES ('legacy',CAST(:review AS jsonb))"""),
                        {"review": '{"summary":{"totalPages":1},"findings":[]}'})
                    importlib.import_module("migrations.versions.0014_evaluation_delivery").upgrade()
                monkeypatch.setattr(capture, "SessionLocal", sessionmaker(
                    bind=conn, join_transaction_mode="create_savepoint",
                ))
                yield conn
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_migration_capture_claims_export_versions_and_events(postgres):
    conn = postgres
    assert conn.execute(text("""SELECT run_id, export_version, previous_successful_run_id,
        processing_result_id FROM redaction_runs ORDER BY run_id""")).all() == [
        ("legacy-1", 1, None, None),
        ("legacy-2", 2, "legacy-1", None),
        ("legacy-failed", None, None, None),
    ]
    row = {"page_number": 1, "page_text": "Synthetic café", "source_items": [],
           "detector_page_text": "", "nomis_module_label": None}
    assert not capture.stage_processing_pages("doc", "job", "wrong-claim", [row])
    assert capture.stage_processing_pages("doc", "job", "claim", [row])
    assert conn.execute(text("SELECT count(*) FROM processing_page_staging")).scalar_one() == 1
    # Revoking the owner erases its unpublished case text automatically.
    conn.execute(text("UPDATE documents SET processing_claim_id='new-claim' WHERE document_id='doc'"))
    assert conn.execute(text("SELECT count(*) FROM processing_page_staging")).scalar_one() == 0
    assert not capture.stage_processing_pages("doc", "job", "claim", [row])
    assert capture.stage_processing_pages("doc", "job", "new-claim", [row])
    result = {
        "summary": {"totalPages": 1, "totalTextItems": 0, "totalFindings": 0},
        "findings": [],
        "subjectDetails": {"subjectName": "", "subjectPrisonNumber": "", "otherPhrases": []},
    }
    provenance = {
        "document_type": "dps_multi", "effective_document_type": "dps_multi",
        "justice_redact_commit_sha": "a" * 40, "model_configuration": {}, "total_images": 0,
    }
    with capture.SessionLocal() as session:
        capture.promote_processing_result(
            session, SimpleNamespace(document_id="doc", filename="example.pdf", document_type="dps_multi",
                            processing_started_at=None, processing_attempt_count=1),
            "job", "new-claim", result, datetime.now(timezone.utc), provenance,
        )
        session.commit()
    assert conn.execute(text("SELECT page_text FROM processing_pages")).scalar_one() == row["page_text"]
    assert conn.execute(text("SELECT count(*) FROM processing_page_staging")).scalar_one() == 0
    conn.execute(text("""INSERT INTO review_results (document_id,review_json,processing_result_id)
        VALUES ('doc','{}','job')"""))
    conn.execute(text("""INSERT INTO redaction_decisions (document_id,revision,decisions_json)
        VALUES ('doc',1,'{}')"""))
    assert conn.execute(text("SELECT processing_result_id FROM redaction_decisions WHERE document_id='doc'")).scalar_one() == "job"
    for run_id, terminal_status in (("r1","completed"), ("r2","failed"), ("r3","completed")):
        conn.execute(text("""INSERT INTO redaction_runs (run_id,document_id,status)
            VALUES (:run,'doc','enqueueing')"""), {"run": run_id})
        conn.execute(text("""UPDATE redaction_runs SET status='retrying' WHERE run_id=:run"""), {"run": run_id})
        conn.execute(text("""UPDATE redaction_runs SET status=:status, completed_at=now()
            WHERE run_id=:run"""), {"status": terminal_status, "run": run_id})
    assert conn.execute(text("""SELECT run_id,export_version,previous_successful_run_id,processing_result_id
        FROM redaction_runs WHERE document_id='doc' ORDER BY run_id""")).all() == [
        ("r1", 1, None, "job"), ("r2", None, None, "job"), ("r3", 2, "r1", "job"),
    ]
    conn.execute(text("UPDATE redaction_runs SET status='completed' WHERE run_id='r3'"))
    assert conn.execute(text("""SELECT event_type, count(*) FROM evaluation_events
        WHERE document_id='doc' GROUP BY event_type ORDER BY event_type""")).all() == [
        ("apply_failed", 1), ("export_completed", 2), ("processing_published", 1),
    ]


def test_daily_delivery_durable_assignment_and_frozen_state(postgres):
    from datetime import timedelta
    from app.cli.evaluation_export_store import EvaluationStore

    conn = postgres
    # SQLAlchemy retains the outer rollback-only isolated schema transaction;
    # the raw connection's transaction() creates nested savepoints.
    raw = conn.connection.driver_connection
    store = EvaluationStore(raw)
    future = datetime.now(timezone.utc) + timedelta(days=1)
    first = store.reserve(cutoff=future, delivery_date=future.date(), bucket="ap-test", prefix="justice-redact-rds")
    assert first is not None
    assert {e["run_id"] for e in store.events(first["batch_id"])} == {"legacy-1", "legacy-2", "legacy-failed"}
    doc_state = next(s for s in store.states(first["batch_id"])
                     if s["document_id"] == "doc" and s["state_kind"] == "document")
    assert store.state_payload(first["batch_id"], doc_state)["status"] == "processing"
    # A new change must not modify the in-flight batch or get discarded by ack.
    conn.execute(text("UPDATE documents SET status='failed', error_message='UNSUPPORTED_PDF_CONTENT' WHERE document_id='doc'"))
    assert store.state_payload(first["batch_id"], doc_state)["status"] == "processing"
    again = store.reserve(cutoff=future+timedelta(days=1), delivery_date=future.date(),
                          bucket="ap-test", prefix="justice-redact-rds")
    assert again["batch_id"] == first["batch_id"]
    with pytest.raises(RuntimeError, match="DESTINATION_CHANGED"):
        store.reserve(cutoff=future, delivery_date=future.date(), bucket="different", prefix="justice-redact-rds")
    store.acknowledge(first["batch_id"], "a"*64)
    assert conn.execute(text("SELECT count(*) FROM evaluation_batch_states WHERE payload IS NOT NULL")).scalar_one() == 0
    second = store.reserve(cutoff=future, delivery_date=future.date(),
                           bucket="ap-test", prefix="justice-redact-rds")
    assert second["batch_id"] != first["batch_id"]
    assert store.events(second["batch_id"]) == []
    state = next(s for s in store.states(second["batch_id"]) if s["document_id"] == "doc")
    assert store.state_payload(second["batch_id"], state)["error_message"] == "UNSUPPORTED_PDF_CONTENT"
    store.acknowledge(second["batch_id"], "b"*64)
    assert store.reserve(cutoff=future, delivery_date=future.date(),
                         bucket="ap-test", prefix="justice-redact-rds") is None
    # A previously unobserved terminal event with an old occurrence timestamp
    # remains eligible: batch assignment, not event-ID or clock watermark.
    conn.execute(text("""INSERT INTO redaction_runs (run_id,document_id,status,completed_at)
        VALUES ('late','legacy','completed','2026-01-01T01:00:00Z')"""))
    late = store.reserve(cutoff=future, delivery_date=future.date(),
                         bucket="ap-test", prefix="justice-redact-rds")
    assert [e["run_id"] for e in store.events(late["batch_id"])] == ["late"]
