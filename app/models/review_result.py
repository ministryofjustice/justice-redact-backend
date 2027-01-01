from sqlalchemy import Column, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import deferred

from app.models.base import Base


class ReviewResult(Base):
    __tablename__ = "review_results"

    document_id = Column(
        String,
        ForeignKey("documents.document_id"),
        primary_key=True,
    )

    review_json = Column(JSONB, nullable=False)

    page_text = deferred(
        Column(JSONB, nullable=True)
    )

    justice_redact_commit_sha = deferred(
        Column(String(40), nullable=True)
    )

    model_configuration = deferred(
        Column(JSONB, nullable=True)
    )
