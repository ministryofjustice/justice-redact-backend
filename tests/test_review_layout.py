from copy import deepcopy

import pytest

from app.services.review_layout import (
    build_heading_profile,
    collect_heading_size_keys,
    finalise_review_page_layout,
)


def page(number=1, size=32):
    return {
        "pageNumber": number,
        "textItems": [
            {"itemId": "heading", "text": "Synthetic heading"},
            {"itemId": "body", "text": "Synthetic body"},
        ],
        "tables": [],
        "images": [],
        "layout": {
            "version": 1,
            "blocks": [
                {
                    "kind": "text",
                    "itemId": "heading",
                    "role": "heading",
                    "headingLevel": 1,
                    "headingSizeKey": size,
                },
                {
                    "kind": "text",
                    "itemId": "body",
                    "role": "paragraph",
                },
            ],
        },
    }


def test_heading_levels_are_consistent_across_chunks():
    first = page(1, 40)
    second = page(101, 32)
    third = page(201, 24)
    fourth = page(301, 32)

    keys = set()

    for chunk in [[first], [second], [third], [fourth]]:
        keys.update(collect_heading_size_keys(chunk))

    profile = build_heading_profile(keys)

    assert profile == [40, 32, 24]

    results = [
        finalise_review_page_layout(entry, profile)
        for entry in [first, second, third, fourth]
    ]

    assert [
        entry["layout"]["blocks"][0]["headingLevel"]
        for entry in results
    ] == [1, 2, 3, 2]


def test_finalisation_does_not_mutate_canonical_content():
    original = page()
    snapshot = deepcopy(original)

    result = finalise_review_page_layout(original, [40, 32])

    assert original == snapshot
    assert result["textItems"] == original["textItems"]
    assert result["layout"]["blocks"][0]["headingLevel"] == 2

    assert "headingSizeKey" not in result["layout"]["blocks"][0]


def test_missing_canonical_reference_is_rejected():
    original = page()
    original["layout"]["blocks"].pop()

    with pytest.raises(
        ValueError,
        match="INCOMPLETE_REVIEW_LAYOUT_COVERAGE",
    ):
        collect_heading_size_keys([original])


def test_duplicate_reference_is_rejected():
    original = page()

    original["layout"]["blocks"].append(
        deepcopy(original["layout"]["blocks"][0])
    )

    with pytest.raises(
        ValueError,
        match="DUPLICATE_REVIEW_LAYOUT_REFERENCE",
    ):
        collect_heading_size_keys([original])


def test_unknown_reference_is_rejected():
    original = page()
    original["layout"]["blocks"][1]["itemId"] = "unknown"

    with pytest.raises(
        ValueError,
        match="INCOMPLETE_REVIEW_LAYOUT_COVERAGE",
    ):
        collect_heading_size_keys([original])


def test_unregistered_heading_is_rejected():
    with pytest.raises(
        ValueError,
        match="UNREGISTERED_REVIEW_HEADING_KEY",
    ):
        finalise_review_page_layout(page(), [40])


def test_legacy_page_without_layout_is_preserved():
    original = {"pageNumber": 1, "textItems": []}

    assert finalise_review_page_layout(original, None) == original


def test_versioned_page_requires_heading_profile():
    with pytest.raises(
        ValueError,
        match="REVIEW_HEADING_PROFILE_REQUIRED",
    ):
        finalise_review_page_layout(page(), None)


def test_new_manifest_cannot_deliver_missing_layout():
    with pytest.raises(ValueError, match="REVIEW_LAYOUT_REQUIRED"):
        finalise_review_page_layout({"pageNumber": 1}, [])


def test_heading_depth_is_bounded():
    profile = [40, 36, 32, 28, 24, 20, 16]

    result = finalise_review_page_layout(
        page(size=16),
        profile,
    )

    assert result["layout"]["blocks"][0]["headingLevel"] == 5


@pytest.mark.parametrize("profile", [
    [32, 40],
    [40, 40, 32],
    [40, True],
    [40, 0],
])
def test_invalid_heading_profile_is_rejected(profile):
    with pytest.raises(ValueError):
        finalise_review_page_layout(page(), profile)
