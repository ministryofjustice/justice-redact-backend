from app.services.review_asset_integrity import (
    ReviewPageRangeError,
    read_review_json,
    validate_published_review_result,
    validate_review_manifest,
    validate_stored_review_chunk,
)
from app.services.document_processing_failures import (
    ReviewAssetIntegrityError,
)
from app.services.review_image_numbering import (
    assign_review_image_numbers,
    count_review_images,
)
from app.services.review_result_store import get_review_result
from app.services.s3_keys import (
    document_review_chunk_key,
    document_review_manifest_key,
    document_review_search_chunk_key,
    processing_review_chunk_key,
    processing_review_manifest_key,
    processing_review_search_chunk_key,
    processing_claim_review_manifest_key,
    processing_claim_review_chunk_key,
    processing_claim_review_search_chunk_key,
)
from app.services.s3_service import download_json_from_s3


def _get_manifest_chunks(
    document_id: str,
) -> tuple[list[dict], str | None, str | None]:
    result = get_review_result(document_id)

    (
        total_pages,
        job_id,
        claim_id,
        expected_digest,
    ) = validate_published_review_result(
        result,
        document_id=document_id,
    )

    if job_id is None:
        manifest_key = document_review_manifest_key(
            document_id
        )

    elif claim_id is None:
        manifest_key = processing_review_manifest_key(
            document_id,
            job_id,
        )

    else:
        manifest_key = processing_claim_review_manifest_key(
            document_id,
            job_id,
            claim_id,
        )

    manifest = read_review_json(
        manifest_key,
        download=download_json_from_s3,
    )

    chunks = validate_review_manifest(
        manifest,
        total_pages=total_pages,
        expected_sha256=expected_digest,
    )

    return chunks, job_id, claim_id


def _review_chunk_key(
    document_id: str,
    chunk_index: int,
    job_id: str | None,
    claim_id: str | None,
) -> str:
    if job_id is None:
        return document_review_chunk_key(
            document_id,
            chunk_index,
        )

    if claim_id is None:
        return processing_review_chunk_key(
            document_id,
            job_id,
            chunk_index,
        )

    return processing_claim_review_chunk_key(
        document_id,
        job_id,
        claim_id,
        chunk_index,
    )


def _search_chunk_key(
    document_id: str,
    chunk_index: int,
    job_id: str | None,
    claim_id: str | None,
) -> str:
    if job_id is None:
        return document_review_search_chunk_key(
            document_id,
            chunk_index,
        )

    if claim_id is None:
        return processing_review_search_chunk_key(
            document_id,
            job_id,
            chunk_index,
        )

    return processing_claim_review_search_chunk_key(
        document_id,
        job_id,
        claim_id,
        chunk_index,
    )


def _has_unnumbered_images(
    pages: list[dict],
) -> bool:
    return any(
        type(image.get("imageNumber")) is not int
        or image["imageNumber"] < 1
        for page in pages
        for image in page["images"]
    )


def get_review_pages(
    *,
    document_id: str,
    page_start: int,
    page_end: int,
) -> list[dict]:
    """Load complete Review pages from overlapping chunks."""

    chunks, job_id, claim_id = _get_manifest_chunks(
        document_id
    )

    total_pages = chunks[-1]["pageEnd"]

    if (
        page_start < 1
        or page_end < page_start
        or page_start > total_pages
    ):
        raise ReviewPageRangeError(
            "Invalid Review page range"
        )

    # Retain compatibility with clients requesting a final
    # batch extending beyond the document's last page.
    page_end = min(page_end, total_pages)

    pages = []
    image_counts: dict[int, int] = {}

    def load_chunk(chunk: dict) -> list[dict]:
        key = _review_chunk_key(
            document_id,
            chunk["chunkIndex"],
            job_id,
            claim_id,
        )

        payload = read_review_json(
            key,
            download=download_json_from_s3,
        )

        return validate_stored_review_chunk(
            payload,
            chunk,
            document_id=document_id,
        )

    def count_chunk_images(chunk: dict) -> int:
        index = chunk["chunkIndex"]

        if index in image_counts:
            return image_counts[index]

        manifest_count = chunk.get("imageCount")

        if type(manifest_count) is int:
            count = manifest_count

        else:
            count = count_review_images(
                load_chunk(chunk)
            )

        image_counts[index] = count

        return count

    for position, chunk in enumerate(chunks):
        if (
            chunk["pageEnd"] < page_start
            or chunk["pageStart"] > page_end
        ):
            continue

        chunk_pages = load_chunk(chunk)

        image_counts[chunk["chunkIndex"]] = (
            count_review_images(chunk_pages)
        )

        if _has_unnumbered_images(chunk_pages):
            # Versioned chunks have already been checked
            # for complete and correct image numbering.
            # Only historical documents reach this branch.
            offset = chunk.get("imageNumberOffset")

            if type(offset) is not int or offset < 0:
                offset = sum(
                    count_chunk_images(previous)
                    for previous in chunks[:position]
                )

            assign_review_image_numbers(
                chunk_pages,
                previous_count=offset,
            )

        pages.extend(
            page
            for page in chunk_pages
            if page_start <= page["pageNumber"] <= page_end
        )

    expected_numbers = list(
        range(page_start, page_end + 1)
    )

    if [
        page["pageNumber"]
        for page in pages
    ] != expected_numbers:
        raise ReviewAssetIntegrityError(
            "REVIEW_PAGE_SEQUENCE_MISMATCH"
        )

    return pages


def get_review_search_pages(
    *,
    document_id: str,
) -> list[dict]:
    """Load complete, validated document-wide search data."""

    pages = []

    chunks, job_id, claim_id = _get_manifest_chunks(
        document_id
    )

    for chunk in chunks:
        key = _search_chunk_key(
            document_id,
            chunk["chunkIndex"],
            job_id,
            claim_id,
        )

        payload = read_review_json(
            key,
            download=download_json_from_s3,
        )

        pages.extend(
            validate_stored_review_chunk(
                payload,
                chunk,
                document_id=document_id,
                search=True,
            )
        )

    return pages
