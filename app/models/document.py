from sqlalchemy import Column, DateTime, ForeignKey, String, Text, Integer, BigInteger
from sqlalchemy.sql import func

from app.models.base import Base


class Document(Base):
    __tablename__ = "documents"

    document_id = Column(String, primary_key=True)

    owner_user_id = Column(
        String,
        ForeignKey(
            "users.user_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
        index=True,
    )

    filename = Column(String, nullable=False)
    status = Column(String, nullable=False)
    document_type = Column(String, nullable=False, default="unidentified")
    warning_reason = Column(String, nullable=True)
    warning_acknowledged_at = Column(
        DateTime(timezone=True),
        nullable=True,
    )
    abandoned_at = Column(
        DateTime(timezone=True),
        nullable=True,
    )
    processing_job_id = Column(String, nullable=True)
    processing_progress = Column(
        Integer,
        nullable=False,
        default=0,
    )
    processing_attempt_count = Column(
        Integer,
        nullable=False,
        default=0,
    )
    processing_claim_id = Column(
        String,
        nullable=True,
    )
    processing_lease_expires_at = Column(
        DateTime(timezone=True),
        nullable=True,
    )
    current_redaction_run_id = Column(
        String,
        ForeignKey("redaction_runs.run_id"),
        nullable=True,
    )

    subject_name = Column(Text, nullable=False, default="")
    subject_prison_number = Column(Text, nullable=False, default="")
    other_phrases = Column(Text, nullable=False, default="")

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    processing_started_at = Column(DateTime(timezone=True), nullable=True)
    processing_completed_at = Column(DateTime(timezone=True), nullable=True)

    ready_notification_sent_at = Column(
        DateTime(timezone=True),
        nullable=True,
    )

    redaction_started_at = Column(DateTime(timezone=True), nullable=True)
    redaction_completed_at = Column(DateTime(timezone=True), nullable=True)

    error_message = Column(Text, nullable=True)

    data_revision = Column(
        BigInteger,
        nullable=False,
        server_default="1",
    )

    extracted_revision = Column(
        BigInteger,
        nullable=False,
        server_default="0",
    )
