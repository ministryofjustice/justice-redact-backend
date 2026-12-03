from copy import deepcopy

import pytest
from pydantic import ValidationError

from app.models.redaction_models import (
    ApplyRedactionsRequest,
    SaveRedactionDecisionsRequest,
    MAX_IMAGE_AREA_NUMBER,
)
from app.services.image_area_numbering import (
    ImageAreaNumberingError,
    normalize_saved_image_area_numbering,
    prepare_image_area_numbering,
)


MISSING = object()
KEY = "1:image-1"


def area(area_id, number=MISSING, *, page=1, image="image-1"):
    decision = {
        "kind": "image_area",
        "pageNumber": page,
        "imageId": image,
        "areaId": area_id,
        "rect": {
            "x0": 0.1,
            "y0": 0.2,
            "x1": 0.5,
            "y1": 0.6,
        },
        "action": "redact",
        "source": "manual",
    }

    if number is not MISSING:
        decision["areaNumber"] = number

    return decision


def envelope(decisions, counters=MISSING):
    result = {
        "documentId": "document-123",
        "decisions": decisions,
    }

    if counters is not MISSING:
        result["imageAreaCounters"] = counters

    return result


def numbers(state):
    return [
        decision["areaNumber"]
        for decision in state["decisions"]
        if decision["kind"] == "image_area"
    ]


def test_legacy_areas_are_numbered_in_saved_order():
    original = envelope([
        area("a"),
        area("b"),
        area("c"),
    ])

    before = deepcopy(original)

    restored = normalize_saved_image_area_numbering(original)

    assert numbers(restored) == [1, 2, 3]
    assert restored["imageAreaCounters"] == {KEY: 3}

    # Reading legacy state must not mutate stored data.
    assert original == before


def test_legacy_numbers_are_independent_per_image_and_page():
    restored = normalize_saved_image_area_numbering(
        envelope([
            area("a"),
            area("b", image="image-2"),
            area("c", page=2),
            area("d"),
        ])
    )

    assert numbers(restored) == [1, 1, 1, 2]
    assert restored["imageAreaCounters"] == {
        "1:image-1": 2,
        "1:image-2": 1,
        "2:image-1": 1,
    }


def test_deleting_older_areas_preserves_surviving_numbers():
    previous = envelope(
        [
            area("a", 1),
            area("b", 2),
            area("c", 3),
            area("d", 4),
            area("e", 5),
        ],
        {KEY: 5},
    )

    result = prepare_image_area_numbering(
        previous,
        envelope(
            [area("a", 1), area("e", 5)],
            {KEY: 5},
        ),
    )

    assert numbers(result) == [1, 5]
    assert result["imageAreaCounters"] == {KEY: 5}


def test_new_area_uses_next_number_after_highest_is_deleted():
    previous = envelope(
        [area("a", 1), area("e", 5)],
        {KEY: 5},
    )

    result = prepare_image_area_numbering(
        previous,
        envelope(
            [area("a", 1), area("f", 6)],
            {KEY: 6},
        ),
    )

    assert numbers(result) == [1, 6]


def test_numbering_continues_after_all_areas_are_removed():
    previous = envelope(
        [area("a", 1), area("e", 5)],
        {KEY: 5},
    )

    empty = prepare_image_area_numbering(
        previous,
        envelope([], {KEY: 5}),
    )

    restored = normalize_saved_image_area_numbering(empty)

    assert restored["decisions"] == []
    assert restored["imageAreaCounters"] == {KEY: 5}

    result = prepare_image_area_numbering(
        restored,
        envelope([area("f", 6)], {KEY: 6}),
    )

    assert numbers(result) == [6]


def test_legacy_client_preserves_previously_assigned_numbers():
    previous = envelope(
        [area("a", 1), area("e", 5)],
        {KEY: 7},
    )

    result = prepare_image_area_numbering(
        previous,
        envelope([area("e"), area("new")]),
    )

    assert numbers(result) == [5, 8]
    assert result["imageAreaCounters"] == {KEY: 8}


def test_legacy_client_cannot_reset_counter_by_removing_all_areas():
    previous = envelope(
        [area("e", 5)],
        {KEY: 7},
    )

    empty = prepare_image_area_numbering(
        previous,
        envelope([]),
    )

    result = prepare_image_area_numbering(
        empty,
        envelope([area("new")]),
    )

    assert numbers(result) == [8]


def test_allows_gaps_from_creations_deleted_before_autosave():
    result = prepare_image_area_numbering(
        envelope([], {KEY: 2}),
        envelope([area("new", 5)], {KEY: 6}),
    )

    assert numbers(result) == [5]
    assert result["imageAreaCounters"] == {KEY: 6}


def test_allows_counter_only_updates():
    result = prepare_image_area_numbering(
        envelope([], {KEY: 2}),
        envelope([], {KEY: 5}),
    )

    assert result["decisions"] == []
    assert result["imageAreaCounters"] == {KEY: 5}


def test_numbering_does_not_change_geometry():
    original = area("a", 1)

    result = prepare_image_area_numbering(
        {},
        envelope([original], {KEY: 1}),
    )

    assert result["decisions"][0]["rect"] == original["rect"]
    assert result["decisions"][0]["areaId"] == original["areaId"]


@pytest.mark.parametrize(
    "incoming",
    [
        envelope([area("new", 4)], {KEY: 7}),
        envelope([area("new", 7)], {KEY: 7}),
        envelope([area("existing", 8)], {KEY: 8}),
        envelope([], {KEY: 6}),
        envelope([], {}),
        envelope([area("new", 9)], {KEY: 8}),
        envelope([area("new")], {KEY: 8}),
        envelope([area("new", 8)]),
        envelope(
            [area("a", 8), area("b", 8)],
            {KEY: 8},
        ),
        envelope(
            [area("a", 8), area("a", 9)],
            {KEY: 9},
        ),
    ],
)
def test_rejects_inconsistent_numbering(incoming):
    previous = envelope(
        [area("existing", 5)],
        {KEY: 7},
    )

    with pytest.raises(ImageAreaNumberingError):
        prepare_image_area_numbering(previous, incoming)


@pytest.mark.parametrize(
    "key",
    [
        "image-1",
        "0:image-1",
        "01:image-1",
        "1:",
        "1: ",
        "-1:image-1",
        "invalid:image-1",
        "1:" + "x" * 513,
    ],
)
def test_rejects_invalid_counter_scopes(key):
    with pytest.raises(ImageAreaNumberingError):
        prepare_image_area_numbering(
            {},
            envelope([], {key: 1}),
        )


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        0,
        -1,
        1.5,
        "1",
        MAX_IMAGE_AREA_NUMBER + 1,
    ],
)
def test_api_rejects_invalid_area_numbers(value):
    with pytest.raises(ValidationError):
        SaveRedactionDecisionsRequest.model_validate({
            **envelope([area("a", value)], {KEY: 1}),
            "expectedRevision": 0,
        })


@pytest.mark.parametrize(
    "value",
    [True, 0, -1, 1.5, "1", MAX_IMAGE_AREA_NUMBER + 1],
)
def test_api_rejects_invalid_counter_values(value):
    with pytest.raises(ValidationError):
        SaveRedactionDecisionsRequest.model_validate({
            **envelope([], {KEY: value}),
            "expectedRevision": 0,
        })


def test_rejects_counter_overflow():
    previous = envelope(
        [],
        {KEY: MAX_IMAGE_AREA_NUMBER},
    )

    with pytest.raises(ImageAreaNumberingError):
        prepare_image_area_numbering(
            previous,
            envelope([area("new")]),
        )


def test_worker_request_model_accepts_numbered_decisions():
    snapshot = envelope(
        [area("a", 5)],
        {KEY: 7},
    )

    request = ApplyRedactionsRequest.model_validate({
        **snapshot,
        "expectedRevision": 4,
    })

    assert request.decisions[0].areaNumber == 5
    assert request.decisions[0].rect.model_dump() == (
        snapshot["decisions"][0]["rect"]
    )


def test_documents_without_image_areas_keep_existing_shape():
    original = envelope([
        {
            "kind": "page",
            "pageNumber": 1,
            "action": "delete",
            "source": "manual",
        }
    ])

    assert normalize_saved_image_area_numbering(original) == original
    assert prepare_image_area_numbering({}, original) == original
