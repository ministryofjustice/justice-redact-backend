from copy import deepcopy

import pytest

from app.services import review_data_service
from app.services.document_processing_failures import (
    ReviewAssetIntegrityError,
)


def _pages(start, end):
    return [
        {
            "pageNumber": number,
            "textItems": [],
            "tables": [],
            "images": [],
        }
        for number in range(start, end + 1)
    ]


def _result(document_id, total_pages, assets=None):
    result = {
        "documentId": document_id,
        "summary": {
            "totalPages": total_pages,
            "totalFindings": 0,
        },
        "pages": [],
        "findings": [],
    }

    if assets is not None:
        result["processingAssets"] = assets

    return result


def _chunk(index, start, end):
    return {
        "chunkIndex": index,
        "pageStart": start,
        "pageEnd": end,
    }


def _configure(
    monkeypatch,
    *,
    responses,
    total_pages,
    assets=None,
):
    reads = []

    monkeypatch.setattr(
        review_data_service,
        "get_review_result",
        lambda document_id: _result(
            document_id,
            total_pages,
            assets,
        ),
    )

    def download(key):
        reads.append(key)
        return deepcopy(responses[key])

    monkeypatch.setattr(
        review_data_service,
        "download_json_from_s3",
        download,
    )

    return reads


def test_get_review_pages_loads_only_overlapping_chunks(
    monkeypatch,
):
    prefix = "documents/document-123/review"

    manifest_key = f"{prefix}/manifest.json"
    first_key = f"{prefix}/chunks/0001.json"
    second_key = f"{prefix}/chunks/0002.json"

    responses = {
        manifest_key: {
            "chunkSize": 100,
            "totalPages": 300,
            "chunks": [
                _chunk(1, 1, 100),
                _chunk(2, 101, 200),
                _chunk(3, 201, 300),
            ],
        },
        first_key: {"pages": _pages(1, 100)},
        second_key: {"pages": _pages(101, 200)},
    }

    reads = _configure(
        monkeypatch,
        responses=responses,
        total_pages=300,
    )

    pages = review_data_service.get_review_pages(
        document_id="document-123",
        page_start=76,
        page_end=125,
    )

    assert pages == _pages(76, 125)

    assert reads == [
        manifest_key,
        first_key,
        second_key,
    ]


def test_get_review_pages_loads_single_storage_chunk_when_possible(
    monkeypatch,
):
    prefix = "documents/document-123/review"

    manifest_key = f"{prefix}/manifest.json"
    first_key = f"{prefix}/chunks/0001.json"

    reads = _configure(
        monkeypatch,
        total_pages=200,
        responses={
            manifest_key: {
                "chunkSize": 100,
                "totalPages": 200,
                "chunks": [
                    _chunk(1, 1, 100),
                    _chunk(2, 101, 200),
                ],
            },
            first_key: {"pages": _pages(1, 100)},
        },
    )

    pages = review_data_service.get_review_pages(
        document_id="document-123",
        page_start=1,
        page_end=50,
    )

    assert pages == _pages(1, 50)

    assert reads == [
        manifest_key,
        first_key,
    ]


def test_get_review_search_pages_combines_chunks_in_page_order(
    monkeypatch,
):
    prefix = "documents/document-123/review"

    manifest_key = f"{prefix}/manifest.json"
    first_key = f"{prefix}/search/0001.json"
    second_key = f"{prefix}/search/0002.json"

    first_pages = _pages(1, 100)
    second_pages = _pages(101, 200)

    first_pages[0]["textItems"] = [
        {
            "itemId": "item-1",
            "text": "first page",
        }
    ]

    second_pages[0]["textItems"] = [
        {
            "itemId": "item-101",
            "text": "later page",
        }
    ]

    reads = _configure(
        monkeypatch,
        total_pages=200,
        responses={
            manifest_key: {
                "chunkSize": 100,
                "totalPages": 200,
                "chunks": [
                    _chunk(2, 101, 200),
                    _chunk(1, 1, 100),
                ],
            },
            first_key: {"pages": first_pages},
            second_key: {"pages": second_pages},
        },
    )

    pages = review_data_service.get_review_search_pages(
        document_id="document-123",
    )

    assert pages == first_pages + second_pages

    assert reads == [
        manifest_key,
        first_key,
        second_key,
    ]


@pytest.mark.parametrize(
    "layout, first_index",
    [
        ("job", 0),
        ("claim", 1),
    ],
)
def test_review_data_uses_published_processing_assets(
    monkeypatch,
    layout,
    first_index,
):
    document_id = "document-123"
    job_id = "job-456"
    claim_id = "claim-winning"

    assets = {
        "layout": layout,
        "jobId": job_id,
    }

    prefix = (
        f"documents/{document_id}/"
        f"processing-jobs/{job_id}"
    )

    if layout == "claim":
        assets["claimId"] = claim_id
        prefix += f"/claims/{claim_id}"

    prefix += "/review"

    manifest_key = f"{prefix}/manifest.json"

    review_key = (
        f"{prefix}/chunks/{first_index:04d}.json"
    )

    search_key = (
        f"{prefix}/search/{first_index:04d}.json"
    )

    reads = _configure(
        monkeypatch,
        total_pages=10,
        assets=assets,
        responses={
            manifest_key: {
                "chunks": [
                    _chunk(first_index, 1, 10),
                ],
            },
            review_key: {"pages": _pages(1, 10)},
            search_key: {"pages": _pages(1, 10)},
        },
    )

    pages = review_data_service.get_review_pages(
        document_id=document_id,
        page_start=1,
        page_end=1,
    )

    assert pages == _pages(1, 1)

    search = review_data_service.get_review_search_pages(
        document_id=document_id,
    )

    assert search == _pages(1, 10)

    assert reads == [
        manifest_key,
        review_key,
        manifest_key,
        search_key,
    ]


def test_review_data_rejects_incomplete_claim_metadata(
    monkeypatch,
):
    monkeypatch.setattr(
        review_data_service,
        "get_review_result",
        lambda document_id: _result(
            document_id,
            10,
            {
                "layout": "claim",
                "jobId": "job-456",
            },
        ),
    )

    def unexpected_download(key):
        pytest.fail("Unexpected S3 read")

    monkeypatch.setattr(
        review_data_service,
        "download_json_from_s3",
        unexpected_download,
    )

    with pytest.raises(
        ReviewAssetIntegrityError,
        match="INVALID_PROCESSING_ASSET_METADATA",
    ):
        review_data_service.get_review_pages(
            document_id="document-123",
            page_start=1,
            page_end=10,
        )
