from types import SimpleNamespace

import pytest

from app.services.redaction_integrity import (
    RedactionIntegrityError,
    is_explicit_vetter_resolution,
)


def classify(decision, vetter, advisory):
    return is_explicit_vetter_resolution(
        decision,
        vetter_decision_ids={
            id(entry) for entry in vetter
        },
        advisory_decision_ids={
            id(entry) for entry in advisory
        },
    )


@pytest.mark.parametrize(
    "source",
    ["manual", "ai"],
)
def test_explicit_vetter_decision_is_applied(
    source,
):
    decision = SimpleNamespace(
        source=source,
        action="redact",
    )

    assert classify(
        decision,
        [decision],
        [],
    )


def test_advisory_ai_suggestion_is_not_applied():
    decision = SimpleNamespace(
        source="ai",
        action="suggest",
    )

    assert not classify(
        decision,
        [],
        [decision],
    )


def test_unrecognised_resolved_decision_is_rejected():
    decision = SimpleNamespace(
        source="manual",
    )

    with pytest.raises(
        RedactionIntegrityError,
        match="AMBIGUOUS_RESOLVED_DECISION_OWNERSHIP",
    ):
        classify(decision, [], [])


def test_overlapping_decision_ownership_is_rejected():
    decision = SimpleNamespace(
        source="ai",
    )

    with pytest.raises(
        RedactionIntegrityError,
        match="AMBIGUOUS_RESOLVED_DECISION_OWNERSHIP",
    ):
        classify(
            decision,
            [decision],
            [decision],
        )


def test_identical_decision_values_do_not_change_ownership():
    accepted = SimpleNamespace(
        source="ai",
        action="redact",
        start=0,
        end=1,
    )

    advisory = SimpleNamespace(
        source="ai",
        action="redact",
        start=0,
        end=1,
    )

    assert accepted == advisory

    assert classify(
        accepted,
        [accepted],
        [advisory],
    )

    assert not classify(
        advisory,
        [accepted],
        [advisory],
    )
