import pytest
from pydantic import ValidationError

from app.models.redaction_models import ImageAreaRedactionDecision
from app.services.redaction_service import build_pdf_handler_decisions


def decision(rect):
    return ImageAreaRedactionDecision(
        kind="image_area",
        pageNumber=1,
        imageId="image-1",
        areaId="area-1",
        areaNumber=1,
        rect=rect,
        action="redact",
        source="manual",
    )


FULL = {
    "x0": -0.05,
    "y0": -0.1,
    "x1": 1.05,
    "y1": 1.1,
    "drawnWidth": 400,
    "drawnHeight": 200,
}


@pytest.mark.parametrize(
    "rect, expected",
    [
        (FULL, (0, 0, 1, 1)),
        (
            {**FULL, "x0": 0.25, "y1": 0.6},
            (0.25, 0, 1, 0.6),
        ),
        (
            {**FULL, "x1": 0.0025},
            (0, 0, 0.0025, 1),
        ),
        (
            {"x0": 0.2, "y0": 0.3, "x1": 0.7, "y1": 1},
            (0.2, 0.3, 0.7, 1),
        ),
    ],
)
def test_restore_then_convert(rect, expected):
    original = decision(rect)

    restored = ImageAreaRedactionDecision.model_validate_json(
        original.model_dump_json()
    )

    assert restored.rect.model_dump() == rect

    result, = build_pdf_handler_decisions(
        "document-1",
        [restored],
    )

    assert result.area_id == "area-1"

    assert result.rect.model_dump() == {
        "x0": expected[0],
        "y0": expected[1],
        "x1": expected[2],
        "y1": expected[3],
    }

    # PDF conversion must never mutate the persisted decision.
    assert restored.rect.model_dump() == rect


@pytest.mark.parametrize(
    "change",
    [
        {"x1": -0.01},
        {"x1": 0},
        {"x0": 1},
        {"x0": 1.01},
        {"y1": -0.01},
        {"y1": 0},
        {"y0": 1},
        {"y0": 1.01},
        {"x0": -0.051},
        {"y1": 1.101},
        {"drawnWidth": 0},
        {"drawnHeight": float("inf")},
        {"x0": float("nan")},
        {"x0": 0.8, "x1": 0.7},
    ],
)
def test_reject_invalid_padded_area(change):
    with pytest.raises(ValidationError):
        decision({**FULL, **change})
