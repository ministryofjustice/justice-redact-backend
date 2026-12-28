"""Immutable evaluation inputs for a successfully published processing job."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from app.models.base import Base


class ProcessingResult(Base):
    __tablename__ = "processing_results"
    __table_args__ = (
        CheckConstraint("total_pages > 0", name="ck_processing_results_page_count"),
        CheckConstraint(
            "total_text_items >= 0 AND total_findings >= 0 AND total_images >= 0",
            name="ck_processing_results_counts",
        ),
        CheckConstraint(
            "document_type IN ('nomis','dps','dps_multi','unidentified') AND "
            "effective_document_type = CASE WHEN document_type = 'unidentified' "
            "THEN 'nomis' ELSE document_type END",
            name="ck_processing_results_document_types",
        ),
        CheckConstraint(
            "justice_redact_commit_sha ~ '^[0-9a-f]{40}$'",
            name="ck_processing_results_commit_sha",
        ),
    )

    # New processing job IDs are UUID strings, matching existing RDS identifiers.
    processing_result_id = Column(String, primary_key=True)
    document_id = Column(String, ForeignKey("documents.document_id"), nullable=False, index=True)
    published_claim_id = Column(String, nullable=False)
    document_type = Column(String, nullable=False)
    effective_document_type = Column(String, nullable=False)
    justice_redact_commit_sha = Column(String(40), nullable=False)
    processed_at = Column(DateTime(timezone=True), nullable=False, index=True)
    processing_started_at = Column(DateTime(timezone=True))
    processing_attempt_count = Column(Integer)
    filename = Column(Text, nullable=False)
    subject_name = Column(Text, nullable=False)
    subject_prison_number = Column(Text, nullable=False)
    other_phrases = Column(JSONB, nullable=False)
    total_pages = Column(Integer, nullable=False)
    total_text_items = Column(Integer, nullable=False)
    total_findings = Column(Integer, nullable=False)
    total_images = Column(Integer, nullable=False)
    model_configuration = Column(JSONB, nullable=False)
    ai_findings = Column(JSONB, nullable=False)


class ProcessingPage(Base):
    __tablename__ = "processing_pages"
    __table_args__ = (
        CheckConstraint("page_number > 0", name="ck_processing_pages_number"),
    )
    processing_result_id = Column(
        String, ForeignKey("processing_results.processing_result_id", ondelete="CASCADE"),
        primary_key=True,
    )
    page_number = Column(Integer, primary_key=True)
    page_text = Column(Text, nullable=False)
    source_items = Column(JSONB, nullable=False)
    detector_page_text = Column(Text, nullable=False)
    nomis_module_label = Column(String, nullable=True)
    page_metadata = Column(JSONB)


class ProcessingPageStaging(Base):
    """Only the winning worker claim can promote pages into published results."""
    __tablename__ = "processing_page_staging"
    __table_args__ = (
        CheckConstraint("page_number > 0", name="ck_processing_staging_number"),
    )
    processing_job_id = Column(String, primary_key=True)
    claim_id = Column(String, primary_key=True)
    page_number = Column(Integer, primary_key=True)
    document_id = Column(String, ForeignKey("documents.document_id"), nullable=False, index=True)
    page_text = Column(Text, nullable=False)
    source_items = Column(JSONB, nullable=False)
    detector_page_text = Column(Text, nullable=False)
    nomis_module_label = Column(String, nullable=True)
    page_metadata = Column(JSONB)
    staged_at = Column(DateTime(timezone=True), nullable=False, index=True)
