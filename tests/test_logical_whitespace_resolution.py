from types import SimpleNamespace

import pytest

from app.models.redaction_models import (
    validate_utf16_decision_range,
)
from app.services.redaction_integrity import (
    RedactionIntegrityError,
    assert_manual_resolution_complete,
)
from app.services.redaction_service import (
    has_applied_content_redactions,
)


def decision(kind="text", text=" "):
    return SimpleNamespace(
        kind=kind,
        text=text,
        page_number=1,
        item_id="item_1",
        cell_id="cell_1",
        action="redact",
        source="manual",
    )


def logical_resolution():
    return SimpleNamespace(
        page_number=1,
        logical_only=True,
        source_character_ids=[],
        precise_boxes=[],
    )


def validate(original, resolved):
    assert_manual_resolution_complete(
        requested_decisions=[original],
        resolved_decisions=[(original, resolved)],
        document_id="document_1",
        run_id="run_1",
        claim_id="claim_1",
    )


@pytest.mark.parametrize(
    "text",
    [" ", "\n", "\t", "  "],
)
def test_nonempty_whitespace_range_is_valid(text):
    validate_utf16_decision_range(
        0,
        len(text),
        text,
    )


@pytest.mark.parametrize(
    "kind",
    ["text", "table_cell"],
)
def test_verified_logical_only_resolution_is_complete(kind):
    validate(
        decision(kind),
        logical_resolution(),
    )


def test_logical_only_non_whitespace_is_rejected():
    with pytest.raises(
        RedactionIntegrityError,
        match="INVALID_LOGICAL_ONLY_RESOLUTION",
    ):
        validate(
            decision(text="Alice"),
            logical_resolution(),
        )


def test_logical_only_resolution_cannot_include_boxes():
    resolved = logical_resolution()
    resolved.precise_boxes = [object()]

    with pytest.raises(
        RedactionIntegrityError,
        match="INVALID_LOGICAL_ONLY_RESOLUTION",
    ):
        validate(decision(), resolved)


def test_unresolved_whitespace_is_not_logical_only():
    resolved = logical_resolution()
    resolved.logical_only = False

    with pytest.raises(
        RedactionIntegrityError,
        match="MANUAL_RESOLUTION_HAS_NO_BOXES",
    ):
        validate(decision(), resolved)


def test_logical_only_does_not_qualify_as_content_removal():
    assert not has_applied_content_redactions(
        resolved_decisions=[
            (decision(), logical_resolution()),
        ],
        excluded_page_numbers=[],
    )


def test_physical_whitespace_qualifies_as_content_removal():
    resolved = SimpleNamespace(
        page_number=1,
        logical_only=False,
        precise_boxes=[object()],
        source_character_ids=[0],
    )

    validate(decision(), resolved)

    assert has_applied_content_redactions(
        resolved_decisions=[
            (decision(), resolved),
        ],
        excluded_page_numbers=[],
    )
