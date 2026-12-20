from copy import deepcopy

import pymupdf
import pytest

from botocore.exceptions import ClientError
from fastapi import HTTPException

from app.api.routers import documents, review
from app.services import review_data_service
from app.services.auth_service import AuthenticatedUser
from app.services.document_processing_failures import (
    REVIEW_CONTENT_INCOMPLETE,
    ReviewAssetIntegrityError,
)
from app.services.review_asset_integrity import (
    ReviewAssetUnavailableError,
    ReviewPageRangeError,
    json_sha256,
    read_review_image,
    read_review_json,
    validate_review_manifest,
)


DOCUMENT_ID = "document-123"
JOB_ID = "job-123"
CLAIM_ID = "claim-123"

PREFIX = (
    f"documents/{DOCUMENT_ID}/"
    f"processing-jobs/{JOB_ID}/"
    f"claims/{CLAIM_ID}"
)

MANIFEST_KEY = f"{PREFIX}/review/manifest.json"
REVIEW_KEY = f"{PREFIX}/review/chunks/0001.json"
SEARCH_KEY = f"{PREFIX}/review/search/0001.json"

USER = AuthenticatedUser(
    user_id="user-123",
    email="user@justice.gov.uk",
)


def _png_bytes():
    pixmap = pymupdf.Pixmap(
        pymupdf.csRGB,
        pymupdf.IRect(0, 0, 4, 4),
        False,
    )

    pixmap.clear_with(128)

    return pixmap.tobytes("png")


def _page(number):
    return {
        "pageNumber": number,
        "textItems": [],
        "tables": [],
        "images": [],
    }


def _image(number=1):
    return {
        "imageId": f"image-{number}",
        "imageNumber": number,
        "bbox": {
            "x0": 10,
            "y0": 10,
            "x1": 100,
            "y1": 100,
        },
        "imageUrl": (
            f"/documents/{DOCUMENT_ID}"
            f"/images/image-{number}.png"
        ),
        "previewSha256": "a" * 64,
    }


def _stored_assets():
    page = _page(1)

    page["textItems"] = [
        {
            "itemId": "item-1",
            "text": "Example content",
        }
    ]

    page["tables"] = [
        {
            "tableId": "table-1",
            "rows": [
                {
                    "cells": [
                        {
                            "cellId": "cell-1",
                            "text": "Example table cell",
                        }
                    ]
                }
            ],
        }
    ]

    page["images"] = [_image()]

    descriptor = {
        "chunkIndex": 1,
        "pageStart": 1,
        "pageEnd": 2,
        "imageNumberOffset": 0,
        "imageCount": 1,
    }

    metadata = {
        key: descriptor[key]
        for key in (
            "chunkIndex",
            "pageStart",
            "pageEnd",
        )
    }

    review_chunk = {
        **metadata,
        "pages": [
            page,
            _page(2),
        ],
    }

    search_pages = deepcopy(review_chunk["pages"])

    for search_page in search_pages:
        search_page["images"] = []

    search_chunk = {
        **metadata,
        "pages": search_pages,
    }

    descriptor["reviewSha256"] = json_sha256(
        review_chunk
    )

    descriptor["searchSha256"] = json_sha256(
        search_chunk
    )

    manifest = {
        "integrityVersion": 1,
        "chunkSize": 100,
        "totalPages": 2,
        "totalImages": 1,
        "chunks": [descriptor],
    }

    result = {
        "documentId": DOCUMENT_ID,
        "summary": {
            "totalPages": 2,
            "totalFindings": 0,
        },
        "pages": [],
        "findings": [],
        "processingAssets": {
            "layout": "claim",
            "jobId": JOB_ID,
            "claimId": CLAIM_ID,
            "reviewIntegrityVersion": 1,
            "reviewManifestSha256": json_sha256(
                manifest
            ),
        },
    }

    return result, {
        MANIFEST_KEY: manifest,
        REVIEW_KEY: review_chunk,
        SEARCH_KEY: search_chunk,
    }


def _install(monkeypatch, result, stored):
    reads = []

    def download(key):
        reads.append(key)
        return deepcopy(stored[key])

    monkeypatch.setattr(
        review_data_service,
        "download_json_from_s3",
        download,
    )

    monkeypatch.setattr(
        review_data_service,
        "get_review_result",
        lambda document_id: deepcopy(result),
    )

    return reads


def _get_pages():
    return review_data_service.get_review_pages(
        document_id=DOCUMENT_ID,
        page_start=1,
        page_end=2,
    )


def _rehash_manifest(result, stored):
    result["processingAssets"][
        "reviewManifestSha256"
    ] = json_sha256(
        stored[MANIFEST_KEY]
    )


def _rehash_review_chunk(result, stored):
    descriptor = stored[MANIFEST_KEY]["chunks"][0]

    descriptor["reviewSha256"] = json_sha256(
        stored[REVIEW_KEY]
    )

    _rehash_manifest(result, stored)


def test_canonical_checksum_ignores_dictionary_order():
    assert json_sha256(
        {"a": 1, "b": 2}
    ) == json_sha256(
        {"b": 2, "a": 1}
    )


def test_versioned_review_reads_only_requested_assets(
    monkeypatch,
):
    result, stored = _stored_assets()

    reads = _install(
        monkeypatch,
        result,
        stored,
    )

    assert _get_pages() == stored[REVIEW_KEY]["pages"]

    assert reads == [
        MANIFEST_KEY,
        REVIEW_KEY,
    ]


def test_versioned_search_integrity(monkeypatch):
    result, stored = _stored_assets()

    reads = _install(
        monkeypatch,
        result,
        stored,
    )

    pages = review_data_service.get_review_search_pages(
        document_id=DOCUMENT_ID,
    )

    assert pages == stored[SEARCH_KEY]["pages"]

    assert reads == [
        MANIFEST_KEY,
        SEARCH_KEY,
    ]


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_page",
        "missing_text",
        "missing_table",
        "missing_image",
        "changed_text",
        "changed_image_checksum",
    ],
)
def test_detects_changed_review_content(
    monkeypatch,
    mutation,
):
    result, stored = _stored_assets()

    pages = stored[REVIEW_KEY]["pages"]

    if mutation == "missing_page":
        pages.pop()

    elif mutation == "missing_text":
        pages[0]["textItems"].clear()

    elif mutation == "missing_table":
        pages[0]["tables"].clear()

    elif mutation == "missing_image":
        pages[0]["images"].clear()

    elif mutation == "changed_text":
        pages[0]["textItems"][0]["text"] = (
            "Different content"
        )

    else:
        pages[0]["images"][0][
            "previewSha256"
        ] = "b" * 64

    _install(
        monkeypatch,
        result,
        stored,
    )

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="REVIEW_CHECKSUM_MISMATCH",
    ):
        _get_pages()


def test_detects_changed_search_content(monkeypatch):
    result, stored = _stored_assets()

    stored[SEARCH_KEY]["pages"][0][
        "textItems"
    ].clear()

    _install(monkeypatch, result, stored)

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="REVIEW_CHECKSUM_MISMATCH",
    ):
        review_data_service.get_review_search_pages(
            document_id=DOCUMENT_ID,
        )


def test_rejects_changed_manifest_before_loading_chunks(
    monkeypatch,
):
    result, stored = _stored_assets()

    stored[MANIFEST_KEY]["totalImages"] = 0

    reads = _install(
        monkeypatch,
        result,
        stored,
    )

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="REVIEW_CHECKSUM_MISMATCH",
    ):
        _get_pages()

    assert reads == [MANIFEST_KEY]


@pytest.mark.parametrize(
    "removed",
    [
        "reviewIntegrityVersion",
        "reviewManifestSha256",
    ],
)
def test_rejects_incomplete_integrity_metadata(
    monkeypatch,
    removed,
):
    result, stored = _stored_assets()

    del result["processingAssets"][removed]

    reads = _install(
        monkeypatch,
        result,
        stored,
    )

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="INVALID_REVIEW_INTEGRITY_METADATA",
    ):
        _get_pages()

    assert reads == []


def test_versioned_manifest_cannot_be_downgraded(
    monkeypatch,
):
    result, stored = _stored_assets()

    del result["processingAssets"]["reviewIntegrityVersion"]
    del result["processingAssets"]["reviewManifestSha256"]

    _install(monkeypatch, result, stored)

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="MISSING_REVIEW_INTEGRITY_METADATA",
    ):
        _get_pages()


@pytest.mark.parametrize(
    "mutation",
    [
        "duplicate_page",
        "missing_page",
        "missing_collection",
        "missing_image_checksum",
        "wrong_image_number",
    ],
)
def test_rejects_invalid_versioned_chunk_structure(
    monkeypatch,
    mutation,
):
    result, stored = _stored_assets()

    pages = stored[REVIEW_KEY]["pages"]

    if mutation == "duplicate_page":
        pages[1]["pageNumber"] = 1

    elif mutation == "missing_page":
        pages.pop()

    elif mutation == "missing_collection":
        del pages[0]["tables"]

    elif mutation == "missing_image_checksum":
        del pages[0]["images"][0]["previewSha256"]

    else:
        pages[0]["images"][0]["imageNumber"] = 7

    # Recalculate checksums to demonstrate that structural
    # checks protect the contract independently of hashing.
    _rehash_review_chunk(
        result,
        stored,
    )

    _install(monkeypatch, result, stored)

    with pytest.raises(ReviewAssetIntegrityError):
        _get_pages()


@pytest.mark.parametrize(
    "mutation",
    [
        "gap",
        "overlap",
        "duplicate_index",
        "missing_final_chunk",
        "invalid_chunks",
    ],
)
def test_rejects_incomplete_legacy_manifests(
    mutation,
):
    manifest = {
        "totalPages": 4,
        "chunks": [
            {
                "chunkIndex": 1,
                "pageStart": 1,
                "pageEnd": 2,
            },
            {
                "chunkIndex": 2,
                "pageStart": 3,
                "pageEnd": 4,
            },
        ],
    }

    if mutation == "gap":
        manifest["chunks"][1]["pageStart"] = 4

    elif mutation == "overlap":
        manifest["chunks"][1]["pageStart"] = 2

    elif mutation == "duplicate_index":
        manifest["chunks"][1]["chunkIndex"] = 1

    elif mutation == "missing_final_chunk":
        manifest["chunks"].pop()

    else:
        manifest["chunks"] = None

    with pytest.raises(ReviewAssetIntegrityError):
        validate_review_manifest(
            manifest,
            total_pages=4,
            expected_sha256=None,
        )


def test_rejects_sparse_legacy_review_chunk(
    monkeypatch,
):
    result, stored = _stored_assets()

    del result["processingAssets"]["reviewIntegrityVersion"]
    del result["processingAssets"]["reviewManifestSha256"]

    manifest = stored[MANIFEST_KEY]

    del manifest["integrityVersion"]

    for descriptor in manifest["chunks"]:
        del descriptor["reviewSha256"]
        del descriptor["searchSha256"]

    stored[REVIEW_KEY]["pages"].pop()

    _install(monkeypatch, result, stored)

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="REVIEW_PAGE_SEQUENCE_MISMATCH",
    ):
        _get_pages()


def test_final_batch_can_extend_to_document_end(
    monkeypatch,
):
    result, stored = _stored_assets()

    _install(monkeypatch, result, stored)

    pages = review_data_service.get_review_pages(
        document_id=DOCUMENT_ID,
        page_start=2,
        page_end=50,
    )

    assert [
        page["pageNumber"]
        for page in pages
    ] == [2]


def test_rejects_range_starting_beyond_document(
    monkeypatch,
):
    result, stored = _stored_assets()

    _install(monkeypatch, result, stored)

    with pytest.raises(ReviewPageRangeError):
        review_data_service.get_review_pages(
            document_id=DOCUMENT_ID,
            page_start=3,
            page_end=50,
        )


@pytest.mark.parametrize(
    "code, expected_error",
    [
        ("NoSuchKey", ReviewAssetIntegrityError),
        ("NotFound", ReviewAssetIntegrityError),
        ("404", ReviewAssetIntegrityError),
        ("AccessDenied", ReviewAssetUnavailableError),
        ("NoSuchBucket", ReviewAssetUnavailableError),
        ("SlowDown", ReviewAssetUnavailableError),
        ("ServiceUnavailable", ReviewAssetUnavailableError),
    ],
)
def test_distinguishes_missing_assets_from_storage_failures(
    code,
    expected_error,
):
    def download(key):
        raise ClientError(
            {
                "Error": {
                    "Code": code,
                    "Message": "Example storage failure",
                }
            },
            "GetObject",
        )

    with pytest.raises(expected_error):
        read_review_json(
            "example-key",
            download=download,
        )


def test_rejects_corrupted_json():
    import json

    def download(key):
        return json.loads("{invalid")

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="INVALID_REVIEW_JSON",
    ):
        read_review_json(
            "example-key",
            download=download,
        )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "text",
    ],
)
def test_rejects_non_object_json(payload):
    with pytest.raises(ReviewAssetIntegrityError):
        read_review_json(
            "example-key",
            download=lambda key: payload,
        )


def test_accepts_generated_png_preview():
    image = _png_bytes()

    assert read_review_image(
        "example-key",
        download=lambda key: image,
    ) == image


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"<html>Example error</html>",
        b"\x89PNG\r\n\x1a\n",
    ],
)
def test_rejects_invalid_image_preview(payload):
    with pytest.raises(
        ReviewAssetIntegrityError,
        match="INVALID_IMAGE_PREVIEW",
    ):
        read_review_image(
            "example-key",
            download=lambda key: payload,
        )


def test_rejects_truncated_png():
    with pytest.raises(ReviewAssetIntegrityError):
        read_review_image(
            "example-key",
            download=lambda key: _png_bytes()[:-10],
        )


def _owned_document(monkeypatch, router):
    monkeypatch.setattr(
        router,
        "get_document_for_user_or_404",
        lambda document_id, user_id: {
            "documentId": document_id,
            "status": "ready_for_review",
        },
    )


@pytest.mark.anyio
async def test_review_api_returns_content_integrity_code(
    monkeypatch,
):
    _owned_document(monkeypatch, review)

    def fail(**kwargs):
        raise ReviewAssetIntegrityError(
            "REVIEW_CHECKSUM_MISMATCH"
        )

    monkeypatch.setattr(
        review,
        "get_review_pages",
        fail,
    )

    with pytest.raises(HTTPException) as captured:
        await review.get_document_review_pages(
            DOCUMENT_ID,
            page_start=1,
            page_end=2,
            current_user=USER,
        )

    assert captured.value.status_code == 409

    assert captured.value.detail["code"] == (
        REVIEW_CONTENT_INCOMPLETE
    )


@pytest.mark.anyio
async def test_review_api_preserves_retryable_storage_errors(
    monkeypatch,
):
    _owned_document(monkeypatch, review)

    def fail(**kwargs):
        raise ReviewAssetUnavailableError()

    monkeypatch.setattr(
        review,
        "get_review_search_pages",
        fail,
    )

    with pytest.raises(HTTPException) as captured:
        await review.get_document_review_search(
            DOCUMENT_ID,
            current_user=USER,
        )

    assert captured.value.status_code == 503


@pytest.mark.anyio
async def test_missing_published_review_result_is_integrity_failure(
    monkeypatch,
):
    _owned_document(monkeypatch, review)

    monkeypatch.setattr(
        review,
        "get_review_result",
        lambda document_id: None,
    )

    with pytest.raises(HTTPException) as captured:
        await review.get_document_review(
            DOCUMENT_ID,
            current_user=USER,
        )

    assert captured.value.status_code == 409

    assert captured.value.detail["code"] == (
        REVIEW_CONTENT_INCOMPLETE
    )


@pytest.mark.anyio
async def test_image_endpoint_reads_only_published_claim(
    monkeypatch,
):
    _owned_document(monkeypatch, documents)

    result, _ = _stored_assets()
    image = _png_bytes()
    reads = []

    def get_image(key):
        reads.append(key)
        return image

    monkeypatch.setattr(
        documents,
        "get_review_result",
        lambda document_id: result,
    )

    monkeypatch.setattr(
        documents,
        "get_object_from_s3",
        get_image,
    )

    response = await documents.get_document_image_preview(
        DOCUMENT_ID,
        "image-1",
        current_user=USER,
    )

    assert response.body == image
    assert response.media_type == "image/png"

    assert reads == [
        f"{PREFIX}/previews/image-1.png"
    ]


@pytest.mark.anyio
async def test_invalid_image_endpoint_returns_integrity_code(
    monkeypatch,
):
    _owned_document(monkeypatch, documents)

    result, _ = _stored_assets()

    monkeypatch.setattr(
        documents,
        "get_review_result",
        lambda document_id: result,
    )

    monkeypatch.setattr(
        documents,
        "get_object_from_s3",
        lambda key: b"invalid image",
    )

    with pytest.raises(HTTPException) as captured:
        await documents.get_document_image_preview(
            DOCUMENT_ID,
            "image-1",
            current_user=USER,
        )

    assert captured.value.status_code == 409

    assert captured.value.detail["code"] == (
        REVIEW_CONTENT_INCOMPLETE
    )
