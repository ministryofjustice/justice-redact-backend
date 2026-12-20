"""Stable, non-sensitive document processing failure codes."""


UNSUPPORTED_PDF_CONTENT = "UNSUPPORTED_PDF_CONTENT"
REVIEW_CONTENT_INCOMPLETE = "REVIEW_CONTENT_INCOMPLETE"

PROCESSING_FAILURE_CODES = frozenset({
    UNSUPPORTED_PDF_CONTENT,
    REVIEW_CONTENT_INCOMPLETE,
})


def get_processing_failure_code(
    status: str,
    error_message: str | None,
) -> str | None:
    """
    Expose recognised terminal processing failure codes only.

    Arbitrary exception messages must never become
    machine-readable processing failure codes.
    """
    if (
        status == "failed"
        and isinstance(error_message, str)
        and error_message in PROCESSING_FAILURE_CODES
    ):
        return error_message

    return None


class ReviewAssetIntegrityError(ValueError):
    """Generated Review assets are incomplete or invalid."""

    def __init__(
        self,
        reason: str,
        page_number: int | None = None,
    ) -> None:
        self.reason = reason
        self.page_number = page_number

        super().__init__(reason)
