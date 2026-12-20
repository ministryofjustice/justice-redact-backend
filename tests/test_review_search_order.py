from app.services.document_processing_service import (
    build_review_search_pages,
)


def test_search_projection_preserves_interleaved_content_order():
    page = {
        "pageNumber": 1,
        "offsetEncoding": "utf16-v1",
        "textItems": [
            {"itemId": "first", "text": "First"},
            {"itemId": "last", "text": "Last"},
        ],
        "images": [{"imageId": "image"}],
        "tables": [{
            "tableId": "table",
            "rowCount": 1,
            "columnCount": 2,
            "rows": [{
                "rowIndex": 0,
                "cells": [{
                    "cellId": "merged",
                    "tableId": "table",
                    "rowIndex": 0,
                    "colIndex": 0,
                    "rowSpan": 1,
                    "colSpan": 2,
                    "text": "Table content",
                }],
            }],
        }],
        "layout": {
            "version": 1,
            "blocks": [
                {
                    "kind": "text",
                    "itemId": "first",
                    "role": "paragraph",
                },
                {"kind": "image", "imageId": "image"},
                {"kind": "table", "tableId": "table"},
                {
                    "kind": "text",
                    "itemId": "last",
                    "role": "paragraph",
                },
            ],
        },
    }

    result = build_review_search_pages([page])[0]

    assert result["searchOrder"] == [
        {"kind": "text", "itemId": "first"},
        {"kind": "table", "tableId": "table"},
        {"kind": "text", "itemId": "last"},
    ]

    assert result["images"] == []
    assert "layout" not in result

    table = result["tables"][0]

    assert table["rowCount"] == 1
    assert table["columnCount"] == 2
    assert table["rows"][0]["cells"][0]["colSpan"] == 2


def test_legacy_search_pages_remain_compatible():
    page = {
        "pageNumber": 1,
        "textItems": [],
        "tables": [],
    }

    result = build_review_search_pages([page])[0]

    assert "searchOrder" not in result


def test_compact_search_order_is_validated():
    from app.services.review_layout import (
        validate_review_search_order,
    )

    page = {
        "textItems": [{"itemId": "text"}],
        "tables": [{"tableId": "table"}],
        "searchOrder": [
            {"kind": "table", "tableId": "table"},
            {"kind": "text", "itemId": "text"},
        ],
    }

    validate_review_search_order(page)


def test_versioned_search_rejects_missing_or_invalid_order():
    import pytest

    from app.services.review_layout import (
        validate_review_search_order,
    )

    invalid_orders = [
        None,
        [],
        [{"kind": "text", "itemId": "unknown"}],
        [
            {"kind": "text", "itemId": "text"},
            {"kind": "text", "itemId": "text"},
        ],
    ]

    for order in invalid_orders:
        page = {
            "textItems": [{"itemId": "text"}],
            "tables": [],
            "searchOrder": order,
        }

        with pytest.raises(ValueError):
            validate_review_search_order(page)
