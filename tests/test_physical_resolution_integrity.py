from types import SimpleNamespace

import pytest

from app.services.redaction_integrity import (
    RedactionIntegrityError,
    assert_manual_resolution_complete,
)


def verify(kind, source_ids, box_count=1):
    decision = SimpleNamespace(
        kind=kind,
        page_number=1,
        item_id="item_1",
        cell_id="cell_1",
    )

    resolved = SimpleNamespace(
        page_number=1,
        precise_boxes=[
            object()
            for _ in range(box_count)
        ],
        source_character_ids=source_ids,
    )

    assert_manual_resolution_complete(
        requested_decisions=[decision],
        resolved_decisions=[(decision, resolved)],
        document_id="document_1",
        run_id="run_1",
        claim_id="claim_1",
    )


@pytest.mark.parametrize(
    "kind",
    ["text", "table_cell"],
)
@pytest.mark.parametrize(
    "source_ids",
    [
        None,
        [],
        [-1],
        [True],
        ["1"],
        [0, 0],
        [0, 1],
    ],
)
def test_invalid_physical_provenance_blocks_export(
    kind,
    source_ids,
):
    with pytest.raises(
        RedactionIntegrityError,
        match="MANUAL_RESOLUTION_PROVENANCE_INVALID",
    ):
        verify(kind, source_ids)


@pytest.mark.parametrize(
    "kind",
    ["text", "table_cell"],
)
def test_valid_character_provenance_is_accepted(kind):
    verify(kind, [0])

    verify(
        kind,
        [0, 5],
        box_count=2,
    )


@pytest.mark.parametrize(
    "kind",
    ["image", "image_area"],
)
def test_image_geometry_does_not_require_text_provenance(
    kind,
):
    decision = SimpleNamespace(
        kind=kind,
        page_number=1,
        image_id="image_1",
    )

    resolved = SimpleNamespace(
        page_number=1,
        boxes=[object()],
    )

    assert_manual_resolution_complete(
        requested_decisions=[decision],
        resolved_decisions=[(decision, resolved)],
        document_id="document_1",
        run_id="run_1",
        claim_id="claim_1",
    )
