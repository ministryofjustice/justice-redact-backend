"""Capture processing provenance, pages and terminal Apply events.

Revision ID: 0013
Revises: 0012

Legacy results are deliberately not assigned model metadata or processing
identities. Existing successful Apply versions are ranked once. The old
exporter continues to work during rollout.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def page_columns():
    return [
        sa.Column("page_number", sa.Integer(), primary_key=True),
        sa.Column("page_text", sa.Text(), nullable=False),
        sa.Column("source_items", JSONB(), nullable=False),
        sa.Column("detector_page_text", sa.Text(), nullable=False),
        sa.Column("nomis_module_label", sa.String(), nullable=True),
    ]


def upgrade():
    op.create_table(
        "processing_results",
        sa.Column("processing_result_id", sa.String(), primary_key=True),
        sa.Column("document_id", sa.String(), sa.ForeignKey("documents.document_id"), nullable=False),
        sa.Column("published_claim_id", sa.String(), nullable=False),
        sa.Column("document_type", sa.String(), nullable=False),
        sa.Column("effective_document_type", sa.String(), nullable=False),
        sa.Column("justice_redact_commit_sha", sa.String(40), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("subject_name", sa.Text(), nullable=False),
        sa.Column("subject_prison_number", sa.Text(), nullable=False),
        sa.Column("other_phrases", JSONB(), nullable=False),
        sa.Column("total_pages", sa.Integer(), nullable=False),
        sa.Column("total_text_items", sa.Integer(), nullable=False),
        sa.Column("total_findings", sa.Integer(), nullable=False),
        sa.Column("total_images", sa.Integer(), nullable=False),
        sa.Column("model_configuration", JSONB(), nullable=False),
        sa.Column("ai_findings", JSONB(), nullable=False),
        sa.CheckConstraint("total_pages > 0", name="ck_processing_results_page_count"),
        sa.CheckConstraint(
            "total_text_items >= 0 AND total_findings >= 0 AND total_images >= 0",
            name="ck_processing_results_counts",
        ),
        sa.CheckConstraint(
            "document_type IN ('nomis','dps','dps_multi','unidentified') AND "
            "effective_document_type = CASE WHEN document_type = 'unidentified' "
            "THEN 'nomis' ELSE document_type END",
            name="ck_processing_results_document_types",
        ),
        sa.CheckConstraint(
            "justice_redact_commit_sha ~ '^[0-9a-f]{40}$'",
            name="ck_processing_results_commit_sha",
        ),
    )
    op.create_index("ix_processing_results_document_id", "processing_results", ["document_id"])
    op.create_index("ix_processing_results_processed_at", "processing_results", ["processed_at"])
    op.create_table(
        "processing_pages",
        sa.Column(
            "processing_result_id", sa.String(),
            sa.ForeignKey("processing_results.processing_result_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        *page_columns(),
        sa.CheckConstraint("page_number > 0", name="ck_processing_pages_number"),
    )
    op.create_table(
        "processing_page_staging",
        sa.Column("processing_job_id", sa.String(), primary_key=True),
        sa.Column("claim_id", sa.String(), primary_key=True),
        *page_columns(),
        sa.Column("document_id", sa.String(), sa.ForeignKey("documents.document_id"), nullable=False),
        sa.Column("staged_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("page_number > 0", name="ck_processing_staging_number"),
    )
    op.create_index("ix_processing_page_staging_document_id", "processing_page_staging", ["document_id"])
    op.create_index("ix_processing_page_staging_staged_at", "processing_page_staging", ["staged_at"])
    for table in ("review_results", "redaction_decisions", "redaction_runs"):
        op.add_column(table, sa.Column("processing_result_id", sa.String(), nullable=True))
        op.create_foreign_key(
            f"fk_{table}_processing_result", table, "processing_results",
            ["processing_result_id"], ["processing_result_id"],
        )
    op.add_column("redaction_runs", sa.Column("export_version", sa.Integer(), nullable=True))
    op.add_column("redaction_runs", sa.Column("previous_successful_run_id", sa.String(), nullable=True))
    op.create_foreign_key(
        "fk_redaction_runs_previous_successful_run", "redaction_runs", "redaction_runs",
        ["previous_successful_run_id"], ["run_id"],
    )
    # Completion order, deterministic tie breakers. Do not infer the original
    # processing job or SHA for legacy runs.
    op.execute("""
        WITH ranked AS (
            SELECT run_id,
                row_number() OVER w AS version,
                lag(run_id) OVER w AS previous_run_id
            FROM redaction_runs
            WHERE status = 'completed'
            WINDOW w AS (
                PARTITION BY document_id
                ORDER BY completed_at NULLS LAST, created_at, run_id
            )
        )
        UPDATE redaction_runs AS r
        SET export_version = ranked.version, previous_successful_run_id = ranked.previous_run_id
        FROM ranked WHERE r.run_id = ranked.run_id
    """)
    op.create_unique_constraint(
        "uq_redaction_runs_export_version", "redaction_runs", ["document_id", "export_version"]
    )
    op.create_check_constraint(
        "ck_redaction_runs_export_version", "redaction_runs",
        "(status = 'completed' AND export_version IS NOT NULL AND export_version > 0) "
        "OR (status <> 'completed' AND export_version IS NULL AND previous_successful_run_id IS NULL)",
    )
    op.create_table(
        "evaluation_events",
        sa.Column("event_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("event_key", sa.String(), nullable=False, unique=True),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("document_id", sa.String(), sa.ForeignKey("documents.document_id"), nullable=False),
        sa.Column("processing_result_id", sa.String(), sa.ForeignKey("processing_results.processing_result_id")),
        sa.Column("run_id", sa.String(), sa.ForeignKey("redaction_runs.run_id")),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(event_type = 'processing_published' AND processing_result_id IS NOT NULL AND run_id IS NULL) "
            "OR (event_type IN ('export_completed','apply_failed','apply_cancelled') AND run_id IS NOT NULL)",
            name="ck_evaluation_events_identity",
        ),
    )
    op.create_index("ix_evaluation_events_document_id", "evaluation_events", ["document_id"])
    op.create_index("ix_evaluation_events_occurred_at", "evaluation_events", ["occurred_at"])

    # Revocation or replacement of a worker claim must not leave unpublished
    # full case text behind. All stage writes take the same document-row lock.
    op.execute("""
        CREATE FUNCTION jr_evaluation_cleanup_staging() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM processing_page_staging s
            WHERE s.document_id = NEW.document_id AND (
                NEW.status <> 'processing'
                OR s.processing_job_id IS DISTINCT FROM NEW.processing_job_id
                OR s.claim_id IS DISTINCT FROM NEW.processing_claim_id
            );
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER jr_evaluation_cleanup_staging
        AFTER UPDATE OF status, processing_job_id, processing_claim_id ON documents
        FOR EACH ROW
        WHEN (OLD.status IS DISTINCT FROM NEW.status
            OR OLD.processing_job_id IS DISTINCT FROM NEW.processing_job_id
            OR OLD.processing_claim_id IS DISTINCT FROM NEW.processing_claim_id)
        EXECUTE FUNCTION jr_evaluation_cleanup_staging()
    """)
    # Database triggers cover both current and older workers during a rolling
    # deployment. Version allocation executes under the document-row lock
    # already held by the authoritative completion transaction.
    op.execute("""
        CREATE FUNCTION jr_evaluation_prepare_run() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                -- The frozen requested decisions have the processing identity
                -- of the review revision being applied. Legacy drafts are NULL.
                SELECT rd.processing_result_id INTO NEW.processing_result_id
                FROM redaction_decisions rd WHERE rd.document_id = NEW.document_id;
            END IF;
            IF NEW.status = 'completed' AND NEW.export_version IS NULL THEN
                PERFORM 1 FROM documents WHERE document_id = NEW.document_id FOR UPDATE;
                SELECT export_version, run_id INTO NEW.export_version, NEW.previous_successful_run_id
                FROM redaction_runs
                WHERE document_id = NEW.document_id AND status = 'completed'
                    AND export_version IS NOT NULL AND run_id <> NEW.run_id
                ORDER BY export_version DESC LIMIT 1;
                NEW.export_version := COALESCE(NEW.export_version, 0) + 1;
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER jr_evaluation_prepare_run
        BEFORE INSERT OR UPDATE OF status ON redaction_runs
        FOR EACH ROW EXECUTE FUNCTION jr_evaluation_prepare_run()
    """)
    op.execute("""
        CREATE FUNCTION jr_evaluation_bind_draft() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            SELECT rr.processing_result_id INTO NEW.processing_result_id
            FROM review_results rr WHERE rr.document_id = NEW.document_id;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER jr_evaluation_bind_draft
        BEFORE INSERT OR UPDATE OF revision, decisions_json ON redaction_decisions
        FOR EACH ROW EXECUTE FUNCTION jr_evaluation_bind_draft()
    """)
    op.execute("""
        CREATE FUNCTION jr_evaluation_record_processing() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO evaluation_events
                (event_key,event_type,document_id,processing_result_id,occurred_at)
            VALUES ('processing:' || NEW.processing_result_id, 'processing_published',
                NEW.document_id, NEW.processing_result_id, NEW.processed_at);
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER jr_evaluation_record_processing AFTER INSERT ON processing_results
        FOR EACH ROW EXECUTE FUNCTION jr_evaluation_record_processing()
    """)
    op.execute("""
        CREATE FUNCTION jr_evaluation_record_run() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status IN ('completed','failed','cancelled') THEN
                INSERT INTO evaluation_events
                    (event_key,event_type,document_id,processing_result_id,run_id,occurred_at)
                VALUES ('run:' || NEW.run_id,
                    CASE NEW.status WHEN 'completed' THEN 'export_completed'
                        WHEN 'failed' THEN 'apply_failed' ELSE 'apply_cancelled' END,
                    NEW.document_id, NEW.processing_result_id, NEW.run_id,
                    COALESCE(NEW.completed_at, NEW.cancelled_at, statement_timestamp()))
                ON CONFLICT (event_key) DO NOTHING;
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER jr_evaluation_record_run AFTER INSERT OR UPDATE OF status ON redaction_runs
        FOR EACH ROW EXECUTE FUNCTION jr_evaluation_record_run()
    """)
    # Seed all retained terminal runs, regardless of age. A missing historical
    # terminal time is not reconstructed: occurrence uses the retained best
    # available timestamp, with the original timestamps left unchanged.
    op.execute("""
        INSERT INTO evaluation_events (event_key,event_type,document_id,run_id,occurred_at)
        SELECT 'run:' || run_id,
            CASE status WHEN 'completed' THEN 'export_completed'
                WHEN 'failed' THEN 'apply_failed' ELSE 'apply_cancelled' END,
            document_id, run_id,
            COALESCE(completed_at, cancelled_at, started_at, created_at)
        FROM redaction_runs WHERE status IN ('completed','failed','cancelled')
        ON CONFLICT (event_key) DO NOTHING
    """)


def downgrade():
    # A rollback would irreversibly discard case text and model provenance;
    # require an explicit data-retention/recovery decision instead.
    raise RuntimeError("Evaluation capture migration is forward-only; preserve published data")
