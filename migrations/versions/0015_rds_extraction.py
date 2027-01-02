"""Simplify RDS extraction and preserve existing processing data.

Revision ID: 0015_rds_extraction
Revises: 0014
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "0015_rds_extraction"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Prevent concurrent changes while reconciling the old schema.
    op.execute("""
        LOCK TABLE
            documents,
            review_results,
            redaction_decisions,
            redaction_runs,
            processing_results,
            processing_pages,
            processing_page_staging,
            evaluation_events,
            evaluation_batches,
            evaluation_pending_states,
            evaluation_batch_states
        IN ACCESS EXCLUSIVE MODE
    """)

    # Do not discard unpublished processing inputs or delivery history.
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM processing_page_staging) THEN
                RAISE EXCEPTION
                    'Unpublished processing pages must be resolved before migration';
            END IF;

            IF EXISTS (SELECT 1 FROM evaluation_batches)
                OR EXISTS (SELECT 1 FROM evaluation_batch_states)
            THEN
                RAISE EXCEPTION
                    'Existing evaluation delivery batches require reconciliation';
            END IF;

            IF EXISTS (
                SELECT 1
                FROM processing_results p
                LEFT JOIN review_results r
                    ON r.processing_result_id = p.processing_result_id
                    AND r.document_id = p.document_id
                JOIN documents d ON d.document_id = p.document_id
                WHERE r.document_id IS NULL
                    OR r.review_json->'findings'
                        IS DISTINCT FROM p.ai_findings
                    OR r.review_json->'summary'->>'totalPages'
                        IS DISTINCT FROM p.total_pages::text
                    OR r.review_json->'summary'->>'totalTextItems'
                        IS DISTINCT FROM p.total_text_items::text
                    OR r.review_json->'summary'->>'totalFindings'
                        IS DISTINCT FROM p.total_findings::text
                    OR r.review_json->'subjectDetails'->>'subjectName'
                        IS DISTINCT FROM p.subject_name
                    OR r.review_json->'subjectDetails'->>'subjectPrisonNumber'
                        IS DISTINCT FROM p.subject_prison_number
                    OR r.review_json->'subjectDetails'->'otherPhrases'
                        IS DISTINCT FROM p.other_phrases
                    OR d.processing_completed_at
                        IS DISTINCT FROM p.processed_at
            ) THEN
                RAISE EXCEPTION
                    'Processing result does not match retained review data';
            END IF;

            IF EXISTS (
                SELECT p.processing_result_id
                FROM processing_results p
                LEFT JOIN processing_pages pp
                    ON pp.processing_result_id = p.processing_result_id
                GROUP BY p.processing_result_id, p.total_pages
                HAVING COUNT(pp.page_number) <> p.total_pages
                    OR MIN(pp.page_number) <> 1
                    OR MAX(pp.page_number) <> p.total_pages
            ) THEN
                RAISE EXCEPTION
                    'Existing processing pages are incomplete';
            END IF;
        END;
        $$;
    """)

    # Remove old evaluation triggers before restructuring their tables.
    for table, trigger in (
        ("documents", "jr_evaluation_cleanup_staging"),
        ("documents", "jr_evaluation_document_dirty"),
        ("review_results", "jr_evaluation_legacy_review_dirty"),
        ("redaction_decisions", "jr_evaluation_bind_draft"),
        ("redaction_decisions", "jr_evaluation_draft_dirty"),
        ("redaction_runs", "jr_evaluation_prepare_run"),
        ("redaction_runs", "jr_evaluation_record_run"),
        ("processing_results", "jr_evaluation_record_processing"),
    ):
        op.execute(f"DROP TRIGGER {trigger} ON {table}")

    for function in (
        "jr_evaluation_cleanup_staging",
        "jr_evaluation_prepare_run",
        "jr_evaluation_bind_draft",
        "jr_evaluation_record_processing",
        "jr_evaluation_record_run",
        "jr_evaluation_mark_state",
    ):
        op.execute(f"DROP FUNCTION {function}()")

    # Store all original processing information in review_results.
    op.add_column(
        "review_results",
        sa.Column("page_text", JSONB(), nullable=True),
    )

    op.add_column(
        "review_results",
        sa.Column(
            "justice_redact_commit_sha",
            sa.String(40),
            nullable=True,
        ),
    )

    op.add_column(
        "review_results",
        sa.Column("model_configuration", JSONB(), nullable=True),
    )

    # Preserve the original detector text and reconstruct its exact
    # source spans using the retained historical offsets.
    #
    # Also retain the historical raw PDF text, source items and page
    # metadata where they already exist.
    op.execute("""
        UPDATE review_results AS r
        SET
            page_text = (
                SELECT jsonb_agg(
                    jsonb_build_object(
                        'page_number', pp.page_number,
                        'section_label',
                            CASE
                                WHEN p.effective_document_type = 'nomis'
                                    AND EXISTS (
                                        SELECT 1
                                        FROM processing_pages module_page
                                        WHERE module_page.processing_result_id
                                            = p.processing_result_id
                                            AND module_page.nomis_module_label
                                                IS NOT NULL
                                    )
                                THEN COALESCE(
                                    pp.nomis_module_label,
                                    'unknown_module'
                                )
                                ELSE 'full_document'
                            END,
                        'text', pp.detector_page_text,
                        'source_spans', (
                            SELECT COALESCE(
                                jsonb_agg(
                                    jsonb_build_object(
                                        'start', item.value->'detector_start',
                                        'end', item.value->'detector_end',
                                        'source_type', item.value->'source_type',
                                        'page_number', pp.page_number,
                                        'item_id', item.value->'item_id',
                                        'table_id', item.value->'table_id',
                                        'cell_id', item.value->'cell_id',
                                        'local_start', 0,
                                        'local_end',
                                            char_length(item.value->>'text')
                                    )
                                    ORDER BY item.ordinality
                                ),
                                '[]'::jsonb
                            )
                            FROM jsonb_array_elements(pp.source_items)
                                WITH ORDINALITY AS item(value, ordinality)
                            WHERE item.value->>'detector_start' IS NOT NULL
                        ),
                        'pdf_text', pp.page_text,
                        'source_items', pp.source_items,
                        'page_metadata', pp.page_metadata
                    )
                    ORDER BY pp.page_number
                )
                FROM processing_pages pp
                WHERE pp.processing_result_id = p.processing_result_id
            ),
            justice_redact_commit_sha = p.justice_redact_commit_sha,
            model_configuration = (
                COALESCE(
                    p.model_configuration->'document_settings',
                    '{}'::jsonb
                )
                - 'base_allow_list'
            ) || jsonb_build_object(
                'document_type', p.document_type,
                'effective_document_type', p.effective_document_type,
                'allow_list',
                    p.model_configuration
                        #> '{document_settings,base_allow_list}',
                'subject_allow_list',
                    p.model_configuration->'subject_allow_list',
                'section_policies', (
                    SELECT COALESCE(
                        jsonb_object_agg(
                            policy.key,
                            (
                                policy.value
                                - 'analyser_allow_list'
                                - 'postprocessor_allow_list'
                            ) || jsonb_build_object(
                                'section_label', policy.key,
                                'recognition_allow_list',
                                    policy.value->'analyser_allow_list',
                                'postprocessing_allow_list',
                                    policy.value->'postprocessor_allow_list'
                            )
                        ),
                        '{}'::jsonb
                    )
                    FROM jsonb_each(
                        COALESCE(
                            p.model_configuration->'resolved_section_policies',
                            '{}'::jsonb
                        )
                    ) AS policy(key, value)
                ),
                'detection_window', jsonb_build_object(
                    'max_core_pages',
                        p.model_configuration#>'{detection,max_core_pages}',
                    'max_core_chars',
                        p.model_configuration#>'{detection,max_core_chars}',
                    'context_chars',
                        p.model_configuration#>'{detection,context_chars}'
                ),
                'legacy_capture_configuration', p.model_configuration
            ),
            review_json = jsonb_set(
                r.review_json,
                '{summary,totalImages}',
                to_jsonb(p.total_images),
                true
            )
        FROM processing_results p
        WHERE r.processing_result_id = p.processing_result_id
          AND r.document_id = p.document_id
    """)

    # Review results captured before provenance was available remain NULL.
    op.create_check_constraint(
        "ck_review_results_commit_sha",
        "review_results",
        "justice_redact_commit_sha IS NULL OR "
        "justice_redact_commit_sha ~ '^[0-9a-f]{40}$'",
    )

    # Remove obsolete processing identities once data has been transferred.
    for table in (
        "review_results",
        "redaction_decisions",
        "redaction_runs",
    ):
        op.drop_constraint(
            f"fk_{table}_processing_result",
            table,
            type_="foreignkey",
        )

        op.drop_column(table, "processing_result_id")

    # Keep the existing export_version column and unique constraint.
    # The previous successful run can be found from export_version.
    op.drop_constraint(
        "ck_redaction_runs_export_version",
        "redaction_runs",
        type_="check",
    )

    op.drop_constraint(
        "fk_redaction_runs_previous_successful_run",
        "redaction_runs",
        type_="foreignkey",
    )

    op.drop_column(
        "redaction_runs",
        "previous_successful_run_id",
    )

    op.create_check_constraint(
        "ck_redaction_runs_export_version",
        "redaction_runs",
        "(status = 'completed' AND export_version > 0 "
        "AND export_version IS NOT NULL) "
        "OR (status <> 'completed' AND export_version IS NULL)",
    )

    # Remove obsolete delivery and processing tables in dependency order.
    for table in (
        "evaluation_batch_states",
        "evaluation_events",
        "evaluation_pending_states",
        "evaluation_batches",
        "processing_page_staging",
        "processing_pages",
        "processing_results",
    ):
        op.drop_table(table)

    # Existing documents become eligible for their initial extraction.
    op.add_column(
        "documents",
        sa.Column(
            "data_revision",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )

    op.add_column(
        "documents",
        sa.Column(
            "extracted_revision",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )

    op.create_check_constraint(
        "ck_documents_extraction_revisions",
        "documents",
        "data_revision >= 1 AND extracted_revision >= 0 "
        "AND extracted_revision <= data_revision",
    )

    op.create_index(
        "ix_documents_pending_extraction",
        "documents",
        ["document_id"],
        postgresql_where=sa.text(
            "status IN ("
            "'ready_for_review', 'applying_redactions', "
            "'redaction_complete', 'redaction_failed'"
            ") AND data_revision > extracted_revision"
        ),
    )

    # Acknowledge extraction without generating another revision.
    # Changes to claim/lease fields alone are not analytical changes.
    op.execute("""
        CREATE FUNCTION jr_track_document_changes() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF (
                to_jsonb(NEW) - ARRAY[
                    'data_revision',
                    'extracted_revision',
                    'owner_user_id',
                    'processing_claim_id',
                    'processing_lease_expires_at'
                ]
            ) IS DISTINCT FROM (
                to_jsonb(OLD) - ARRAY[
                    'data_revision',
                    'extracted_revision',
                    'owner_user_id',
                    'processing_claim_id',
                    'processing_lease_expires_at'
                ]
            ) THEN
                NEW.data_revision := OLD.data_revision + 1;
            END IF;

            RETURN NEW;
        END;
        $$;
    """)

    op.execute("""
        CREATE TRIGGER jr_track_document_changes
        BEFORE UPDATE ON documents
        FOR EACH ROW
        EXECUTE FUNCTION jr_track_document_changes()
    """)

    # Relevant child-table changes advance the parent document revision
    # in the same transaction as the source mutation.
    op.execute("""
        CREATE FUNCTION jr_track_document_child_changes() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                UPDATE documents
                SET data_revision = data_revision + 1
                WHERE document_id = OLD.document_id;

                RETURN OLD;
            END IF;

            UPDATE documents
            SET data_revision = data_revision + 1
            WHERE document_id = NEW.document_id;

            RETURN NEW;
        END;
        $$;
    """)

    op.execute("""
        CREATE TRIGGER jr_track_review_changes
        AFTER INSERT OR UPDATE OF
            review_json,
            page_text,
            justice_redact_commit_sha,
            model_configuration
        OR DELETE ON review_results
        FOR EACH ROW
        EXECUTE FUNCTION jr_track_document_child_changes()
    """)

    op.execute("""
        CREATE TRIGGER jr_track_decision_changes
        AFTER INSERT OR UPDATE OF
            decisions_json,
            revision,
            updated_at
        OR DELETE ON redaction_decisions
        FOR EACH ROW
        EXECUTE FUNCTION jr_track_document_child_changes()
    """)

    op.execute("""
        CREATE TRIGGER jr_track_redaction_run_changes
        AFTER INSERT OR UPDATE OF
            review_revision,
            status,
            processing_progress,
            decisions_snapshot,
            attempt_count,
            page_counts,
            error_message,
            created_at,
            started_at,
            completed_at,
            cancelled_at,
            export_version
        OR DELETE ON redaction_runs
        FOR EACH ROW
        EXECUTE FUNCTION jr_track_document_child_changes()
    """)

    # Assign successful export versions using the existing document lock.
    # Failed, cancelled and retrying runs do not consume export versions.
    op.execute("""
        CREATE FUNCTION jr_assign_export_version() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status = 'completed'
                AND NEW.export_version IS NULL
            THEN
                PERFORM 1
                FROM documents
                WHERE document_id = NEW.document_id
                FOR UPDATE;

                SELECT COALESCE(MAX(export_version), 0) + 1
                INTO NEW.export_version
                FROM redaction_runs
                WHERE document_id = NEW.document_id
                    AND status = 'completed'
                    AND run_id <> NEW.run_id;
            END IF;

            RETURN NEW;
        END;
        $$;
    """)

    op.execute("""
        CREATE TRIGGER jr_assign_export_version
        BEFORE INSERT OR UPDATE OF status ON redaction_runs
        FOR EACH ROW
        EXECUTE FUNCTION jr_assign_export_version()
    """)


def downgrade() -> None:
    raise RuntimeError(
        "RDS extraction reconciliation is forward-only; "
        "restore from an approved database backup if reversal is required."
    )
