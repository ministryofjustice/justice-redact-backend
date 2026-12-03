import pytest

from pydantic import ValidationError

from app.models.redaction_models import (
    ApplyRedactionsRequest,
    SaveRedactionDecisionsRequest,
    TextRedactionDecision,
    TableRedactionDecision,
    validate_utf16_decision_range,
)
from app.services.redaction_integrity import (
    RedactionIntegrityError,
)
from app.services.redaction_service import (
    build_pdf_handler_decisions,
    build_ai_pdf_handler_decisions,
)


def make_decision(kind="text", **changes):
    values = {
        "kind": kind,
        "pageNumber": 1,
        "start": 1,
        "end": 3,
        "text": "\U0001f600",
        "action": "redact",
        "source": "manual",
        "offsetEncoding": "utf16-v1",
    }

    if kind == "text":
        model = TextRedactionDecision
        values["itemId"] = "item_1"
    else:
        model = TableRedactionDecision
        values["tableId"] = "table_1"
        values["cellId"] = "cell_1"

    values.update(changes)

    return model(**values)


@pytest.mark.parametrize("kind", ["text", "table_cell"])
def test_versioned_decision_preserves_wire_offsets(kind):
    decision = make_decision(kind)

    converted = build_pdf_handler_decisions(
        "document_1",
        [decision],
    )[0]

    assert converted.document_id == "document_1"
    assert converted.offset_encoding == "utf16-v1"
    assert converted.start == 1
    assert converted.end == 3
    assert converted.text == "\U0001f600"


@pytest.mark.parametrize("kind", ["text", "table_cell"])
def test_unversioned_decision_cannot_be_applied(kind):
    decision = make_decision(
        kind,
        offsetEncoding=None,
    )

    with pytest.raises(
        RedactionIntegrityError,
        match="UNVERSIONED_TEXT_REDACTION_DECISION",
    ):
        build_pdf_handler_decisions(
            "document_1",
            [decision],
        )


@pytest.mark.parametrize("kind", ["text", "table_cell"])
@pytest.mark.parametrize(
    "changes",
    [
        {"start": True},
        {"start": -1},
        {"start": "1"},
        {"start": 1.5},
        {"end": 1},
        {"end": 2},
        {"end": 10**20},
        {"text": ""},
        {"text": "A"},
        {"text": "\ud800"},
        {"offsetEncoding": "codepoint-v1"},
    ],
)
def test_invalid_wire_decision_is_rejected(kind, changes):
    with pytest.raises(ValidationError):
        make_decision(kind, **changes)


@pytest.mark.parametrize(
    "text,length",
    [
        ("\U0001f600", 2),
        ("\U0001f1ec\U0001f1e7", 4),
        ("e\u0301", 2),
        ("\u0645\u0631\u062d\u0628\u0627", 5),
        ("\U00010400", 2),
    ],
)
def test_wire_validation_handles_unicode(text, length):
    validate_utf16_decision_range(
        10,
        10 + length,
        text,
    )


@pytest.mark.parametrize("kind", ["text", "table_cell"])
def test_ai_finding_retains_explicit_encoding(kind):
    finding = {
        "kind": kind,
        "pageNumber": 1,
        "itemId": "item_1",
        "tableId": "table_1",
        "cellId": "cell_1",
        "entityStart": 3,
        "entityEnd": 4,
        "entityText": "B",
        "offsetEncoding": "utf16-v1",
    }

    decision = build_ai_pdf_handler_decisions(
        "document_1",
        [finding],
    )[0]

    assert decision.offset_encoding == "utf16-v1"
    assert decision.start == 3
    assert decision.end == 4
    assert decision.text == "B"
    assert decision.action == "suggest"


def test_unversioned_ai_finding_is_not_reinterpreted():
    finding = {
        "kind": "text",
        "pageNumber": 1,
        "itemId": "item_1",
        "entityStart": 2,
        "entityEnd": 3,
        "entityText": "B",
    }

    with pytest.raises(
        RedactionIntegrityError,
        match="UNVERSIONED_AI_FINDING_OFFSETS",
    ):
        build_ai_pdf_handler_decisions(
            "document_1",
            [finding],
        )


@pytest.mark.parametrize(
    "request_model",
    [ApplyRedactionsRequest, SaveRedactionDecisionsRequest],
)
@pytest.mark.parametrize("kind", ["text", "table_cell"])
def test_request_rejects_unversioned_text_decisions(
    request_model,
    kind,
):
    with pytest.raises(
        ValidationError,
        match="UNVERSIONED_TEXT_REDACTION_DECISION",
    ):
        request_model(
            documentId="document_1",
            expectedRevision=1,
            decisions=[
                make_decision(
                    kind,
                    offsetEncoding=None,
                ),
            ],
        )


@pytest.mark.parametrize(
    "request_model",
    [ApplyRedactionsRequest, SaveRedactionDecisionsRequest],
)
@pytest.mark.parametrize("kind", ["text", "table_cell"])
def test_request_preserves_versioned_text_decisions(
    request_model,
    kind,
):
    request = request_model(
        documentId="document_1",
        expectedRevision=1,
        decisions=[make_decision(kind)],
    )

    decision = request.model_dump(
        exclude_none=True
    )["decisions"][0]

    assert decision["offsetEncoding"] == "utf16-v1"
    assert decision["start"] == 1
    assert decision["end"] == 3
    assert decision["text"] == "\U0001f600"


def test_unicode_decisions_survive_snapshot_roundtrip():
    from copy import deepcopy

    from app.services.image_area_numbering import (
        normalize_saved_image_area_numbering,
        prepare_image_area_numbering,
    )
    from app.services.redaction_integrity import (
        assert_manual_conversion_complete,
    )

    request = SaveRedactionDecisionsRequest(
        documentId="document_1",
        expectedRevision=0,
        decisions=[
            make_decision("text"),
            make_decision("table_cell"),
        ],
    )

    envelope = {
        "documentId": request.documentId,
        "decisions": [
            decision.model_dump(exclude_none=True)
            for decision in request.decisions
        ],
    }

    prepared = prepare_image_area_numbering(
        {},
        deepcopy(envelope),
    )

    normalized = normalize_saved_image_area_numbering(
        deepcopy(prepared),
    )

    assert prepared["decisions"] == envelope["decisions"]
    assert normalized["decisions"] == envelope["decisions"]

    snapshot = deepcopy(prepared)

    reconstructed = ApplyRedactionsRequest.model_validate(
        {
            **snapshot,
            "expectedRevision": 1,
        }
    )

    converted = build_pdf_handler_decisions(
        "document_1",
        reconstructed.decisions,
    )

    assert len(converted) == 2

    for decision in converted:
        assert decision.offset_encoding == "utf16-v1"
        assert decision.start == 1
        assert decision.end == 3
        assert decision.text == "\U0001f600"

    assert_manual_conversion_complete(
        request_decisions=reconstructed.decisions,
        converted_decisions=converted,
        document_id="document_1",
        run_id="run_1",
        claim_id="claim_1",
    )


def test_integrity_rejects_changed_offset_encoding():
    from app.services.redaction_integrity import (
        assert_manual_conversion_complete,
    )

    original = make_decision("text")

    converted = build_pdf_handler_decisions(
        "document_1",
        [original],
    )[0]

    changed = converted.model_copy(
        update={
            "offset_encoding": "codepoint-v1",
        },
    )

    with pytest.raises(
        RedactionIntegrityError,
        match="MANUAL_DECISION_NOT_CONVERTED",
    ):
        assert_manual_conversion_complete(
            request_decisions=[original],
            converted_decisions=[changed],
            document_id="document_1",
            run_id="run_1",
            claim_id="claim_1",
        )
