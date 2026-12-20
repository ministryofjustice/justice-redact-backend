from types import SimpleNamespace

import pytest

from app.services.redaction_integrity import (
    RedactionIntegrityError,
    assert_manual_resolution_complete,
)


def validate(decision, resolved):
    assert_manual_resolution_complete(
        requested_decisions=[decision],
        resolved_decisions=[
            (decision, resolved),
        ],
        document_id="document_1",
        run_id="run_1",
        claim_id="claim_1",
    )


@pytest.mark.parametrize(
    "kind",
    ["text", "table_cell"],
)
def test_text_decisions_cannot_use_line_box_fallback(kind):
    decision = SimpleNamespace(
        kind=kind,
        page_number=1,
        item_id="item_1",
        cell_id="cell_1",
    )

    resolved = SimpleNamespace(
        page_number=1,
        precise_boxes=[],
        line_boxes=[object()],
    )

    with pytest.raises(
        RedactionIntegrityError,
        match="MANUAL_RESOLUTION_HAS_NO_BOXES",
    ):
        validate(decision, resolved)


@pytest.mark.parametrize(
    "kind",
    ["text", "table_cell"],
)
def test_text_decisions_cannot_use_image_box_fallback(kind):
    decision = SimpleNamespace(
        kind=kind,
        page_number=1,
        item_id="item_1",
        cell_id="cell_1",
    )

    resolved = SimpleNamespace(
        page_number=1,
        precise_boxes=[],
        boxes=[object()],
    )

    with pytest.raises(
        RedactionIntegrityError,
        match="MANUAL_RESOLUTION_HAS_NO_BOXES",
    ):
        validate(decision, resolved)


@pytest.mark.parametrize(
    "kind",
    ["text", "table_cell"],
)
def test_text_decisions_accept_precise_geometry(kind):
    decision = SimpleNamespace(
        kind=kind,
        page_number=1,
        item_id="item_1",
        cell_id="cell_1",
    )

    resolved = SimpleNamespace(
        page_number=1,
        precise_boxes=[object()],
        source_character_ids=[0],
    )

    validate(decision, resolved)


@pytest.mark.parametrize(
    "kind",
    ["image", "image_area"],
)
def test_image_decisions_keep_region_geometry_contract(kind):
    decision = SimpleNamespace(
        kind=kind,
        page_number=1,
        image_id="image_1",
    )

    resolved = SimpleNamespace(
        page_number=1,
        boxes=[object()],
    )

    validate(decision, resolved)
