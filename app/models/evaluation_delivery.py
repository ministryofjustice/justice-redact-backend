"""Database checkpoint and durable batch membership for AP delivery."""
from sqlalchemy import CheckConstraint, Column, Date, DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from app.models.base import Base


class EvaluationBatch(Base):
    __tablename__ = "evaluation_batches"
    __table_args__ = (
        CheckConstraint(
            "(published_at IS NULL AND manifest_sha256 IS NULL) OR "
            "(published_at IS NOT NULL AND manifest_sha256 IS NOT NULL)",
            name="ck_evaluation_batches_publication",
        ),
        Index("uq_evaluation_batches_unpublished", text("(1)"), unique=True,
              postgresql_where=text("published_at IS NULL")),
    )
    batch_id = Column(String, primary_key=True)
    delivery_date = Column(Date, nullable=False)
    cutoff = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    destination_bucket = Column(String, nullable=False)
    destination_prefix = Column(String, nullable=False)
    published_at = Column(DateTime(timezone=True))
    manifest_sha256 = Column(String(64))


class EvaluationPendingState(Base):
    __tablename__ = "evaluation_pending_states"
    __table_args__ = (
        CheckConstraint("state_kind IN ('document','draft','legacy_review')",
                        name="ck_evaluation_pending_states_kind"),
    )
    document_id = Column(String, ForeignKey("documents.document_id"), primary_key=True)
    state_kind = Column(String, primary_key=True)
    changed_at = Column(DateTime(timezone=True), nullable=False, index=True)


class EvaluationBatchState(Base):
    __tablename__ = "evaluation_batch_states"
    __table_args__ = (
        CheckConstraint("state_kind IN ('document','draft','legacy_review')",
                        name="ck_evaluation_batch_states_kind"),
    )
    batch_id = Column(String, ForeignKey("evaluation_batches.batch_id"), primary_key=True)
    document_id = Column(String, primary_key=True)
    state_kind = Column(String, primary_key=True)
    changed_at = Column(DateTime(timezone=True), nullable=False)
    payload = Column(JSONB)
