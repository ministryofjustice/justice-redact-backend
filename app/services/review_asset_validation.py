"""Validation of generated Review pages and image previews."""

from math import isfinite
from pathlib import Path
import re

import pymupdf

from app.services.document_processing_failures import (
    ReviewAssetIntegrityError,
)


_IMAGE_ID_PATTERN = re.compile(
    r"[A-Za-z0-9_-]{1,128}"
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_PNG_END = bytes.fromhex(
    "0000000049454e44ae426082"
)


def _finite_number(value) -> bool:
    if type(value) not in {int, float}:
        return False

    try:
        return isfinite(value)
    except OverflowError:
        return False


def _valid_image_bounds(bbox) -> bool:
    if not isinstance(bbox, dict):
        return False

    coordinates = [
        bbox.get(key)
        for key in ("x0", "y0", "x1", "y1")
    ]

    if not all(
        _finite_number(value)
        for value in coordinates
    ):
        return False

    x0, y0, x1, y1 = coordinates

    return x1 > x0 and y1 > y0


def validate_review_chunk_pages(
    pages,
    *,
    page_start: int,
    page_end: int,
    document_id: str | None = None,
) -> int:
    """
    Require an exact page sequence and valid image records.

    When document_id is supplied, also require every
    expected image preview URL to have been assigned.

    Return the validated number of images.
    """
    expected_pages = list(
        range(page_start, page_end + 1)
    )

    if (
        not isinstance(pages, list)
        or len(pages) != len(expected_pages)
    ):
        raise ReviewAssetIntegrityError(
            "REVIEW_PAGE_SEQUENCE_MISMATCH"
        )

    image_ids = set()

    for expected_number, page in zip(
        expected_pages,
        pages,
    ):
        if (
            not isinstance(page, dict)
            or type(page.get("pageNumber")) is not int
            or page["pageNumber"] != expected_number
        ):
            raise ReviewAssetIntegrityError(
                "REVIEW_PAGE_SEQUENCE_MISMATCH",
                expected_number,
            )

        if any(
            not isinstance(page.get(field), list)
            for field in (
                "textItems",
                "tables",
                "images",
            )
        ):
            raise ReviewAssetIntegrityError(
                "INVALID_REVIEW_PAGE",
                expected_number,
            )

        for image in page["images"]:
            if not isinstance(image, dict):
                raise ReviewAssetIntegrityError(
                    "INVALID_REVIEW_IMAGE",
                    expected_number,
                )

            image_id = image.get("imageId")

            if (
                not isinstance(image_id, str)
                or _IMAGE_ID_PATTERN.fullmatch(
                    image_id
                ) is None
                or image_id in image_ids
            ):
                raise ReviewAssetIntegrityError(
                    "INVALID_REVIEW_IMAGE_ID",
                    expected_number,
                )

            if not _valid_image_bounds(
                image.get("bbox")
            ):
                raise ReviewAssetIntegrityError(
                    "INVALID_REVIEW_IMAGE_BOUNDS",
                    expected_number,
                )

            if document_id is not None:
                expected_url = (
                    f"/documents/{document_id}"
                    f"/images/{image_id}.png"
                )

                if image.get("imageUrl") != expected_url:
                    raise ReviewAssetIntegrityError(
                        "MISSING_REVIEW_IMAGE_PREVIEW",
                        expected_number,
                    )

            image_ids.add(image_id)

    return len(image_ids)


def validate_generated_image_preview(
    path: Path,
    *,
    page_number: int,
) -> None:
    """
    Verify that the renderer created a complete,
    decodable PNG image.

    Unexpected filesystem and resource failures are
    allowed to propagate for ordinary retry handling.
    """
    try:
        with path.open("rb") as image_file:
            if (
                image_file.read(len(_PNG_SIGNATURE))
                != _PNG_SIGNATURE
            ):
                raise ReviewAssetIntegrityError(
                    "INVALID_IMAGE_PREVIEW_FORMAT",
                    page_number,
                )

            size = image_file.seek(0, 2)

            if size < (
                len(_PNG_SIGNATURE) + len(_PNG_END)
            ):
                raise ReviewAssetIntegrityError(
                    "TRUNCATED_IMAGE_PREVIEW",
                    page_number,
                )

            image_file.seek(-len(_PNG_END), 2)

            if image_file.read() != _PNG_END:
                raise ReviewAssetIntegrityError(
                    "TRUNCATED_IMAGE_PREVIEW",
                    page_number,
                )

    except FileNotFoundError:
        raise ReviewAssetIntegrityError(
            "IMAGE_PREVIEW_NOT_GENERATED",
            page_number,
        ) from None

    try:
        pixmap = pymupdf.Pixmap(str(path))

    except Exception as exc:
        if (
            isinstance(
                exc,
                (ValueError, pymupdf.FileDataError),
            )
            or type(exc).__name__ in {
                "FzErrorFormat",
                "FzErrorSyntax",
                "FzErrorArgument",
            }
        ):
            raise ReviewAssetIntegrityError(
                "IMAGE_PREVIEW_DECODE_FAILED",
                page_number,
            ) from None

        # Do not reinterpret unexpected resource or
        # operational errors as deterministic PDF failures.
        raise

    if pixmap.width <= 0 or pixmap.height <= 0:
        raise ReviewAssetIntegrityError(
            "EMPTY_IMAGE_PREVIEW",
            page_number,
        )
