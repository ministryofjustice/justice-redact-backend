"""Integrity verification for persisted Review assets."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from app.services.document_processing_failures import (
    ReviewAssetIntegrityError,
)
from app.services.review_asset_validation import (
    validate_review_chunk_pages,
)


REVIEW_INTEGRITY_VERSION = 1

_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_END = bytes.fromhex("0000000049454e44ae426082")


class ReviewAssetUnavailableError(RuntimeError):
    """Review storage could not be accessed."""

    def __init__(self):
        super().__init__("Review storage is temporarily unavailable")


class ReviewResultMissingError(LookupError):
    """No published Review result exists."""


class ReviewPageRangeError(ValueError):
    """The requested page range is outside the document."""


def is_sha256(value) -> bool:
    return (
        isinstance(value, str)
        and _SHA256_PATTERN.fullmatch(value) is not None
    )


def json_sha256(value) -> str:
    """
    Hash canonical JSON independently of dictionary key order.

    This digest represents the decoded JSON content rather than
    the particular whitespace used by the storage serializer.
    """
    try:
        encoded = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("utf-8")

    except (TypeError, ValueError, OverflowError):
        raise ReviewAssetIntegrityError(
            "INVALID_REVIEW_JSON"
        ) from None

    return hashlib.sha256(encoded).hexdigest()


def file_sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(
            source,
            "sha256",
        ).hexdigest()


def verify_json_sha256(value, expected: str) -> None:
    if not is_sha256(expected):
        raise ReviewAssetIntegrityError(
            "INVALID_REVIEW_CHECKSUM"
        )

    if not hmac.compare_digest(
        json_sha256(value),
        expected,
    ):
        raise ReviewAssetIntegrityError(
            "REVIEW_CHECKSUM_MISMATCH"
        )


def _valid_storage_id(value) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
    )


def review_storage_ids(
    assets,
) -> tuple[str | None, str | None]:
    if assets is None:
        return None, None

    if isinstance(assets, dict):
        layout = assets.get("layout")
        job_id = assets.get("jobId")
        claim_id = assets.get("claimId")

        if _valid_storage_id(job_id):
            if layout == "job":
                return job_id, None

            if (
                layout == "claim"
                and _valid_storage_id(claim_id)
            ):
                return job_id, claim_id

    raise ReviewAssetIntegrityError(
        "INVALID_PROCESSING_ASSET_METADATA"
    )


def expected_manifest_sha256(assets) -> str | None:
    if assets is None:
        return None

    if not isinstance(assets, dict):
        raise ReviewAssetIntegrityError(
            "INVALID_PROCESSING_ASSET_METADATA"
        )

    has_integrity_metadata = any(
        key in assets
        for key in (
            "reviewIntegrityVersion",
            "reviewManifestSha256",
        )
    )

    if not has_integrity_metadata:
        return None

    version = assets.get("reviewIntegrityVersion")
    digest = assets.get("reviewManifestSha256")

    if (
        type(version) is not int
        or version != REVIEW_INTEGRITY_VERSION
        or not is_sha256(digest)
        or assets.get("layout") != "claim"
    ):
        raise ReviewAssetIntegrityError(
            "INVALID_REVIEW_INTEGRITY_METADATA"
        )

    return digest


def validate_published_review_result(
    result,
    *,
    document_id: str,
) -> tuple[int, str | None, str | None, str | None]:
    if result is None:
        raise ReviewResultMissingError(
            "Published Review result not found"
        )

    if (
        not isinstance(result, dict)
        or result.get("documentId") != document_id
    ):
        raise ReviewAssetIntegrityError(
            "INVALID_PUBLISHED_REVIEW_RESULT"
        )

    summary = result.get("summary")
    findings = result.get("findings")

    if (
        not isinstance(summary, dict)
        or not isinstance(findings, list)
        or not isinstance(result.get("pages"), list)
    ):
        raise ReviewAssetIntegrityError(
            "INVALID_PUBLISHED_REVIEW_RESULT"
        )

    total_pages = summary.get("totalPages")
    total_findings = summary.get("totalFindings")

    if (
        type(total_pages) is not int
        or total_pages < 1
        or type(total_findings) is not int
        or total_findings != len(findings)
        or any(
            not isinstance(finding, dict)
            for finding in findings
        )
    ):
        raise ReviewAssetIntegrityError(
            "REVIEW_SUMMARY_MISMATCH"
        )

    assets = result.get("processingAssets")
    job_id, claim_id = review_storage_ids(assets)

    return (
        total_pages,
        job_id,
        claim_id,
        expected_manifest_sha256(assets),
    )


def _read_asset(download, key: str):
    try:
        return download(key)

    except ClientError as exc:
        code = exc.response.get(
            "Error", {}
        ).get("Code")

        if code in {"NoSuchKey", "NotFound", "404"}:
            raise ReviewAssetIntegrityError(
                "REVIEW_ASSET_MISSING"
            ) from None

        # AccessDenied, NoSuchBucket and service failures
        # do not establish that a particular asset is absent.
        raise ReviewAssetUnavailableError() from None

    except (BotoCoreError, OSError):
        raise ReviewAssetUnavailableError() from None


def read_review_json(
    key: str,
    *,
    download,
) -> dict:
    try:
        value = _read_asset(download, key)

    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ReviewAssetIntegrityError(
            "INVALID_REVIEW_JSON"
        ) from None

    if not isinstance(value, dict):
        raise ReviewAssetIntegrityError(
            "INVALID_REVIEW_JSON"
        )

    return value


def read_review_image(
    key: str,
    *,
    download,
) -> bytes:
    content = _read_asset(download, key)

    if (
        not isinstance(content, bytes)
        or len(content) <= len(_PNG_SIGNATURE) + len(_PNG_END)
        or not content.startswith(_PNG_SIGNATURE)
        or not content.endswith(_PNG_END)
    ):
        raise ReviewAssetIntegrityError(
            "INVALID_IMAGE_PREVIEW"
        )

    return content


def validate_review_manifest(
    manifest,
    *,
    total_pages: int,
    expected_sha256: str | None,
) -> list[dict]:
    if not isinstance(manifest, dict):
        raise ReviewAssetIntegrityError(
            "INVALID_REVIEW_MANIFEST"
        )

    versioned = expected_sha256 is not None

    if versioned:
        verify_json_sha256(
            manifest,
            expected_sha256,
        )

        if (
            type(manifest.get("integrityVersion")) is not int
            or manifest["integrityVersion"] != REVIEW_INTEGRITY_VERSION
        ):
            raise ReviewAssetIntegrityError(
                "INVALID_REVIEW_MANIFEST_VERSION"
            )

    elif "integrityVersion" in manifest:
        # Never silently downgrade a versioned manifest.
        raise ReviewAssetIntegrityError(
            "MISSING_REVIEW_INTEGRITY_METADATA"
        )

    manifest_total = manifest.get(
        "totalPages",
        None if versioned else total_pages,
    )

    if (
        type(manifest_total) is not int
        or manifest_total != total_pages
    ):
        raise ReviewAssetIntegrityError(
            "REVIEW_MANIFEST_PAGE_COUNT_MISMATCH"
        )

    chunk_size = manifest.get("chunkSize")

    if (
        versioned
        or "chunkSize" in manifest
    ) and (
        type(chunk_size) is not int
        or chunk_size < 1
    ):
        raise ReviewAssetIntegrityError(
            "INVALID_REVIEW_CHUNK_SIZE"
        )

    chunks = manifest.get("chunks")

    if (
        not isinstance(chunks, list)
        or not chunks
        or any(
            not isinstance(chunk, dict)
            or type(chunk.get("chunkIndex")) is not int
            for chunk in chunks
        )
    ):
        raise ReviewAssetIntegrityError(
            "INVALID_REVIEW_MANIFEST_CHUNKS"
        )

    chunks = sorted(
        chunks,
        key=lambda chunk: chunk["chunkIndex"],
    )

    first_index = chunks[0]["chunkIndex"]

    if first_index not in (
        {1} if versioned else {0, 1}
    ):
        raise ReviewAssetIntegrityError(
            "INVALID_REVIEW_CHUNK_INDEX"
        )

    next_page = 1
    running_image_count = 0
    all_image_counts_known = True

    for position, chunk in enumerate(chunks):
        index = chunk["chunkIndex"]
        start = chunk.get("pageStart")
        end = chunk.get("pageEnd")

        if (
            index != first_index + position
            or type(start) is not int
            or type(end) is not int
            or start != next_page
            or end < start
            or end > total_pages
        ):
            raise ReviewAssetIntegrityError(
                "REVIEW_MANIFEST_PAGE_SEQUENCE_MISMATCH"
            )

        if chunk_size is not None:
            expected_end = min(
                start + chunk_size - 1,
                total_pages,
            )

            if end != expected_end:
                raise ReviewAssetIntegrityError(
                    "REVIEW_MANIFEST_CHUNK_RANGE_MISMATCH"
                )

        next_page = end + 1

        for key in (
            "reviewSha256",
            "searchSha256",
        ):
            if versioned and not is_sha256(
                chunk.get(key)
            ):
                raise ReviewAssetIntegrityError(
                    "MISSING_REVIEW_CHUNK_CHECKSUM"
                )

            if not versioned and key in chunk:
                raise ReviewAssetIntegrityError(
                    "MISSING_REVIEW_INTEGRITY_METADATA"
                )

        count = chunk.get("imageCount")
        offset = chunk.get("imageNumberOffset")

        if versioned or "imageCount" in chunk:
            if type(count) is not int or count < 0:
                raise ReviewAssetIntegrityError(
                    "INVALID_REVIEW_IMAGE_COUNT"
                )
        else:
            all_image_counts_known = False

        if versioned or "imageNumberOffset" in chunk:
            if type(offset) is not int or offset < 0:
                raise ReviewAssetIntegrityError(
                    "INVALID_REVIEW_IMAGE_OFFSET"
                )

            if (
                all_image_counts_known
                and offset != running_image_count
            ):
                raise ReviewAssetIntegrityError(
                    "REVIEW_IMAGE_OFFSET_MISMATCH"
                )

        if count is not None:
            running_image_count += count

    if next_page != total_pages + 1:
        raise ReviewAssetIntegrityError(
            "REVIEW_MANIFEST_PAGE_SEQUENCE_MISMATCH"
        )

    if versioned or "totalImages" in manifest:
        total_images = manifest.get("totalImages")

        if (
            type(total_images) is not int
            or total_images < 0
            or (
                all_image_counts_known
                and total_images != running_image_count
            )
        ):
            raise ReviewAssetIntegrityError(
                "REVIEW_MANIFEST_IMAGE_COUNT_MISMATCH"
            )

    return chunks


def _validate_text_and_tables(
    page: dict,
    page_number: int,
) -> None:
    def invalid():
        raise ReviewAssetIntegrityError(
            "INVALID_REVIEW_TEXT_OR_TABLE",
            page_number,
        )

    for item in page["textItems"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("itemId"), str)
            or not item["itemId"]
            or not isinstance(item.get("text"), str)
        ):
            invalid()

    for table in page["tables"]:
        if (
            not isinstance(table, dict)
            or not isinstance(table.get("tableId"), str)
            or not table["tableId"]
            or not isinstance(table.get("rows"), list)
        ):
            invalid()

        for row in table["rows"]:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("cells"), list)
            ):
                invalid()

            for cell in row["cells"]:
                if (
                    not isinstance(cell, dict)
                    or not isinstance(cell.get("cellId"), str)
                    or not cell["cellId"]
                    or not isinstance(cell.get("text"), str)
                ):
                    invalid()


def validate_stored_review_chunk(
    payload: dict,
    descriptor: dict,
    *,
    document_id: str,
    search: bool = False,
) -> list[dict]:
    digest_key = (
        "searchSha256"
        if search
        else "reviewSha256"
    )

    digest = descriptor.get(digest_key)
    versioned = digest is not None

    if versioned:
        verify_json_sha256(payload, digest)

    for key in (
        "chunkIndex",
        "pageStart",
        "pageEnd",
    ):
        if versioned or key in payload:
            if (
                type(payload.get(key)) is not int
                or payload[key] != descriptor[key]
            ):
                raise ReviewAssetIntegrityError(
                    "REVIEW_CHUNK_METADATA_MISMATCH"
                )

    pages = payload.get("pages")

    image_count = validate_review_chunk_pages(
        pages,
        page_start=descriptor["pageStart"],
        page_end=descriptor["pageEnd"],
        document_id=document_id,
    )

    for page in pages:
        _validate_text_and_tables(
            page,
            page["pageNumber"],
        )

    if search:
        if image_count != 0:
            raise ReviewAssetIntegrityError(
                "INVALID_REVIEW_SEARCH_CHUNK"
            )

        return pages

    expected_count = descriptor.get("imageCount")

    if (
        expected_count is not None
        and image_count != expected_count
    ):
        raise ReviewAssetIntegrityError(
            "REVIEW_IMAGE_COUNT_MISMATCH"
        )

    if versioned:
        expected_number = descriptor[
            "imageNumberOffset"
        ] + 1

        for page in pages:
            for image in page["images"]:
                if not is_sha256(
                    image.get("previewSha256")
                ):
                    raise ReviewAssetIntegrityError(
                        "MISSING_IMAGE_PREVIEW_CHECKSUM",
                        page["pageNumber"],
                    )

                if (
                    type(image.get("imageNumber")) is not int
                    or image["imageNumber"] != expected_number
                ):
                    raise ReviewAssetIntegrityError(
                        "REVIEW_IMAGE_NUMBER_MISMATCH",
                        page["pageNumber"],
                    )

                expected_number += 1

    return pages
