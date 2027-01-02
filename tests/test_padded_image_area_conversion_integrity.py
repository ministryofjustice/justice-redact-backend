import pytest

from app.models.redaction_models import ImageAreaRedactionDecision
from app.services.redaction_service import build_pdf_handler_decisions
from app.services.redaction_integrity import (
    RedactionIntegrityError,
    assert_manual_conversion_complete,
)


DOCUMENT_ID = "document-1"
RUN_ID = "run-1"
CLAIM_ID = "claim-1"

AREA_ID = "1c37a2c4-f2b1-4a1c-bf8d-39c7f403cb01"
SECOND_AREA_ID = "1c37a2c4-f2b1-4a1c-bf8d-39c7f403cb02"

FULL_IMAGE = {
    "x0": 0.0,
    "y0": 0.0,
    "x1": 1.0,
    "y1": 1.0,
}

# Geometry captured from the dev conversion failure.
# Contains no document content or personal information.
DEV_FAILURE_RECT = {
    "x0": -0.02619915110994253,
    "y0": -0.028427189133962378,
    "x1": 1.0317019118807047,
    "y1": 1.0134923973796501,
    "drawnWidth": 207.9921875,
    "drawnHeight": 259.984375,
}


def make_padded_rect(x0, y0, x1, y1):
    return {
        "x0": x0,
        "y0": y0,
        "x1": x1,
        "y1": y1,
        "drawnWidth": 400,
        "drawnHeight": 200,
    }


def make_decision(
    rect,
    *,
    area_id=AREA_ID,
    area_number=1,
):
    return ImageAreaRedactionDecision.model_validate({
        "kind": "image_area",
        "pageNumber": 228,
        "imageId": "synthetic-image-1",
        "areaId": area_id,
        "areaNumber": area_number,
        "source": "manual",
        "action": "redact",
        "rect": rect,
    })


def convert(decisions):
    return build_pdf_handler_decisions(
        document_id=DOCUMENT_ID,
        decisions=decisions,
    )


def check_integrity(requested, converted):
    assert_manual_conversion_complete(
        request_decisions=requested,
        converted_decisions=converted,
        document_id=DOCUMENT_ID,
        run_id=RUN_ID,
        claim_id=CLAIM_ID,
    )


@pytest.mark.parametrize(
    ("rectangle", "expected"),
    [
        pytest.param(
            {
                "x0": 0.2,
                "y0": 0.3,
                "x1": 0.8,
                "y1": 0.9,
            },
            {
                "x0": 0.2,
                "y0": 0.3,
                "x1": 0.8,
                "y1": 0.9,
            },
            id="ordinary-bounded-area",
        ),
        pytest.param(
            make_padded_rect(-0.03, 0.2, 0.5, 0.8),
            {"x0": 0, "y0": 0.2, "x1": 0.5, "y1": 0.8},
            id="left-edge",
        ),
        pytest.param(
            make_padded_rect(0.5, 0.2, 1.03, 0.8),
            {"x0": 0.5, "y0": 0.2, "x1": 1, "y1": 0.8},
            id="right-edge",
        ),
        pytest.param(
            make_padded_rect(0.2, -0.05, 0.8, 0.5),
            {"x0": 0.2, "y0": 0, "x1": 0.8, "y1": 0.5},
            id="top-edge",
        ),
        pytest.param(
            make_padded_rect(0.2, 0.5, 0.8, 1.05),
            {"x0": 0.2, "y0": 0.5, "x1": 0.8, "y1": 1},
            id="bottom-edge",
        ),
        pytest.param(
            make_padded_rect(-0.03, -0.05, 0.5, 0.5),
            {"x0": 0, "y0": 0, "x1": 0.5, "y1": 0.5},
            id="top-left-corner",
        ),
        pytest.param(
            DEV_FAILURE_RECT,
            FULL_IMAGE,
            id="exact-dev-failure-geometry",
        ),
    ],
)
def test_valid_image_area_conversion_preserves_integrity(
    rectangle,
    expected,
):
    requested = make_decision(rectangle)

    original = requested.model_dump()

    converted = convert([requested])

    assert len(converted) == 1

    decision = converted[0]

    assert decision.rect.model_dump() == expected
    assert decision.area_id == AREA_ID
    assert decision.image_id == "synthetic-image-1"
    assert decision.page_number == 228
    assert decision.source == "manual"
    assert decision.action == "redact"

    check_integrity(
        [requested],
        converted,
    )

    # Conversion and integrity validation must not modify
    # the user's original padded rectangle or drawing dimensions.
    assert requested.model_dump() == original


@pytest.mark.parametrize(
    "incorrect_x0",
    [0.1, -0.01],
    ids=[
        "incorrectly-narrowed-redaction",
        "unclipped-converted-redaction",
    ],
)
def test_incorrect_converted_geometry_is_rejected(
    incorrect_x0,
):
    requested = make_decision(DEV_FAILURE_RECT)

    converted = convert([requested])[0]

    # Deliberately inject an incorrect conversion result.
    # model_copy does not revalidate, allowing us to test
    # the integrity layer independently of model validation.
    incorrect = converted.model_copy(
        update={
            "rect": converted.rect.model_copy(
                update={"x0": incorrect_x0}
            ),
        },
    )

    with pytest.raises(
        RedactionIntegrityError,
        match="MANUAL_DECISION_NOT_CONVERTED",
    ):
        check_integrity(
            [requested],
            [incorrect],
        )


def test_missing_padded_image_decision_is_rejected():
    requested = make_decision(DEV_FAILURE_RECT)

    with pytest.raises(
        RedactionIntegrityError,
        match="MANUAL_DECISION_NOT_CONVERTED",
    ):
        check_integrity(
            [requested],
            [],
        )


@pytest.mark.parametrize(
    "changed_fields",
    [
        {"area_id": SECOND_AREA_ID},
        {"image_id": "another-image"},
        {"page_number": 229},
    ],
)
def test_incorrect_converted_identity_is_rejected(
    changed_fields,
):
    requested = make_decision(DEV_FAILURE_RECT)

    converted = convert([requested])[0]

    incorrect = converted.model_copy(
        update=changed_fields,
    )

    with pytest.raises(
        RedactionIntegrityError,
        match="MANUAL_DECISION_NOT_CONVERTED",
    ):
        check_integrity(
            [requested],
            [incorrect],
        )


def test_duplicate_padded_image_conversion_is_rejected():
    requested = make_decision(DEV_FAILURE_RECT)

    converted = convert([requested])[0]

    with pytest.raises(
        RedactionIntegrityError,
        match="UNEXPECTED_CONVERTED_DECISION",
    ):
        check_integrity(
            [requested],
            [converted, converted],
        )


def test_independent_areas_with_identical_clipped_geometry():
    first = make_decision(
        DEV_FAILURE_RECT,
    )

    second = make_decision(
        make_padded_rect(-0.02, -0.02, 1.02, 1.02),
        area_id=SECOND_AREA_ID,
        area_number=2,
    )

    converted = convert([first, second])

    assert len(converted) == 2

    assert {
        decision.area_id
        for decision in converted
    } == {
        AREA_ID,
        SECOND_AREA_ID,
    }

    assert all(
        decision.rect.model_dump() == FULL_IMAGE
        for decision in converted
    )

    check_integrity(
        [first, second],
        converted,
    )

    # The validator must still reject the loss of one area,
    # even when both have identical clipped PDF geometry.
    with pytest.raises(
        RedactionIntegrityError,
        match="MANUAL_DECISION_NOT_CONVERTED",
    ):
        check_integrity(
            [first, second],
            converted[:1],
        )
