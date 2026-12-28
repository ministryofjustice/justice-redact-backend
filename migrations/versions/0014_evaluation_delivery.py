"""Durable daily evaluation delivery and additional evaluation metadata.

Revision ID: 0014
Revises: 0013
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    # Nullable for results captured by a phase-1 worker; never invent history.
    op.add_column("processing_results", sa.Column("processing_started_at", sa.DateTime(timezone=True)))
    op.add_column("processing_results", sa.Column("processing_attempt_count", sa.Integer()))
    for table in ("processing_pages", "processing_page_staging"):
        op.add_column(table, sa.Column("page_metadata", JSONB()))

    op.create_table(
        "evaluation_batches",
        sa.Column("batch_id", sa.String(), primary_key=True),
        sa.Column("delivery_date", sa.Date(), nullable=False),
        sa.Column("cutoff", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("destination_bucket", sa.String(), nullable=False),
        sa.Column("destination_prefix", sa.String(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("manifest_sha256", sa.String(64)),
        sa.CheckConstraint(
            "(published_at IS NULL AND manifest_sha256 IS NULL) OR "
            "(published_at IS NOT NULL AND manifest_sha256 IS NOT NULL)",
            name="ck_evaluation_batches_publication",
        ),
    )
    # Only one in-flight batch, even if a manual job also starts.
    op.create_index(
        "uq_evaluation_batches_unpublished", "evaluation_batches",
        [sa.text("(1)")], unique=True, postgresql_where=sa.text("published_at IS NULL"),
    )
    op.add_column("evaluation_events", sa.Column("batch_id", sa.String()))
    op.create_foreign_key("fk_evaluation_events_batch", "evaluation_events", "evaluation_batches",
                          ["batch_id"], ["batch_id"])
    op.create_index("ix_evaluation_events_batch_id", "evaluation_events", ["batch_id"])
    op.create_index("ix_evaluation_events_pending", "evaluation_events", ["event_id", "occurred_at"],
                    postgresql_where=sa.text("batch_id IS NULL"))

    op.create_table(
        "evaluation_pending_states",
        sa.Column("document_id", sa.String(), sa.ForeignKey("documents.document_id"), primary_key=True),
        sa.Column("state_kind", sa.String(), primary_key=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("state_kind IN ('document','draft','legacy_review')",
                           name="ck_evaluation_pending_states_kind"),
    )
    op.create_index("ix_evaluation_pending_states_changed_at", "evaluation_pending_states", ["changed_at"])

    op.create_table(
        "evaluation_batch_states",
        sa.Column("batch_id", sa.String(), sa.ForeignKey("evaluation_batches.batch_id"), primary_key=True),
        sa.Column("document_id", sa.String(), primary_key=True),
        sa.Column("state_kind", sa.String(), primary_key=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        # Freeze the state for a deterministic replay. Clear its sensitive
        # duplicate payload in the same transaction as publication acknowledgement.
        sa.Column("payload", JSONB()),
        sa.CheckConstraint("state_kind IN ('document','draft','legacy_review')",
                           name="ck_evaluation_batch_states_kind"),
    )
    op.execute("""
        CREATE FUNCTION jr_evaluation_mark_state() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE kind text;
        BEGIN
            IF TG_TABLE_NAME = 'documents' THEN
                -- Do not export uploaded-only or rejected files that were
                -- never submitted for processing.
                IF NEW.processing_job_id IS NULL AND NEW.processing_started_at IS NULL
                    AND NEW.processing_completed_at IS NULL AND NEW.processing_attempt_count = 0
                    AND NEW.current_redaction_run_id IS NULL THEN
                    IF TG_OP = 'INSERT' THEN RETURN NEW; END IF;
                    IF OLD.processing_job_id IS NULL AND OLD.processing_started_at IS NULL
                        AND OLD.processing_completed_at IS NULL AND OLD.processing_attempt_count = 0 AND OLD.current_redaction_run_id IS NULL
                    THEN RETURN NEW; END IF;
                END IF;
                kind := 'document';
            ELSIF TG_TABLE_NAME = 'redaction_decisions' THEN
                kind := 'draft';
            ELSIF TG_TABLE_NAME = 'review_results' THEN
                IF NEW.processing_result_id IS NOT NULL THEN RETURN NEW; END IF;
                kind := 'legacy_review';
            END IF;
            INSERT INTO evaluation_pending_states (document_id, state_kind, changed_at)
            VALUES (NEW.document_id, kind, clock_timestamp())
            ON CONFLICT (document_id, state_kind) DO UPDATE
                SET changed_at = EXCLUDED.changed_at;
            RETURN NEW;
        END;
        $$;
    """)
    # No triggers on heartbeat/lease refresh. Intermediate progress is not
    # a change feed event, but the state includes the retained progress at capture.
    op.execute("""
        CREATE TRIGGER jr_evaluation_document_dirty
        AFTER INSERT OR UPDATE OF status, filename, document_type, subject_name,
            subject_prison_number, other_phrases, warning_reason, warning_acknowledged_at,
            abandoned_at, processing_job_id, processing_attempt_count, processing_started_at,
            processing_completed_at, ready_notification_sent_at, current_redaction_run_id,
            redaction_started_at, redaction_completed_at, error_message
        ON documents FOR EACH ROW EXECUTE FUNCTION jr_evaluation_mark_state()
    """)
    op.execute("""
        CREATE TRIGGER jr_evaluation_draft_dirty
        AFTER INSERT OR UPDATE OF revision, decisions_json, updated_at, processing_result_id
        ON redaction_decisions FOR EACH ROW EXECUTE FUNCTION jr_evaluation_mark_state()
    """)
    op.execute("""
        CREATE TRIGGER jr_evaluation_legacy_review_dirty
        AFTER INSERT OR UPDATE OF review_json, processing_result_id
        ON review_results FOR EACH ROW EXECUTE FUNCTION jr_evaluation_mark_state()
    """)
    # Initial backfill from retained RDS only, with explicit legacy completeness.
    op.execute("""
        INSERT INTO evaluation_pending_states (document_id,state_kind,changed_at)
        SELECT document_id,'document', COALESCE(updated_at,created_at)
        FROM documents
        WHERE processing_job_id IS NOT NULL OR processing_started_at IS NOT NULL
            OR processing_completed_at IS NOT NULL OR processing_attempt_count > 0
            OR current_redaction_run_id IS NOT NULL
            OR EXISTS (SELECT 1 FROM review_results r WHERE r.document_id=documents.document_id)
            OR EXISTS (SELECT 1 FROM redaction_runs r WHERE r.document_id=documents.document_id)
        ON CONFLICT DO NOTHING
    """)
    op.execute("""
        INSERT INTO evaluation_pending_states (document_id,state_kind,changed_at)
        SELECT document_id,'draft',updated_at FROM redaction_decisions
        ON CONFLICT DO NOTHING
    """)
    op.execute("""
        INSERT INTO evaluation_pending_states (document_id,state_kind,changed_at)
        SELECT r.document_id,'legacy_review',COALESCE(d.processing_completed_at,d.updated_at,d.created_at)
        FROM review_results r JOIN documents d USING (document_id)
        WHERE r.processing_result_id IS NULL
        ON CONFLICT DO NOTHING
    """)


def downgrade():
    raise RuntimeError("Evaluation delivery migration is forward-only; preserve delivery history")
