"""Durable processing/Apply events consumed by the future daily extractor."""
from sqlalchemy import BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Index, String, text
from app.models.base import Base


class EvaluationEvent(Base):
    __tablename__ = "evaluation_events"
    __table_args__ = (
        Index("ix_evaluation_events_pending", "event_id", "occurred_at",
              postgresql_where=text("batch_id IS NULL")),
        CheckConstraint(
            "(event_type = 'processing_published' AND processing_result_id IS NOT NULL AND run_id IS NULL) "
            "OR (event_type IN ('export_completed','apply_failed','apply_cancelled') AND run_id IS NOT NULL)",
            name="ck_evaluation_events_identity",
        ),
    )
    event_id = Column(BigInteger, primary_key=True, autoincrement=True)
    event_key = Column(String, nullable=False, unique=True)
    event_type = Column(String, nullable=False)
    document_id = Column(String, ForeignKey("documents.document_id"), nullable=False, index=True)
    processing_result_id = Column(String, ForeignKey("processing_results.processing_result_id"), nullable=True)
    run_id = Column(String, ForeignKey("redaction_runs.run_id"), nullable=True)
    occurred_at = Column(DateTime(timezone=True), nullable=False, index=True)
    batch_id = Column(String, ForeignKey("evaluation_batches.batch_id"), index=True)
