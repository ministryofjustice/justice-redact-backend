"""Persistent numbering metadata for partial-image redactions.

Numbers are scoped to an individual page and image. They are
review metadata and never determine PDF redaction geometry.
"""

from app.models.redaction_models import MAX_IMAGE_AREA_NUMBER


class ImageAreaNumberingError(ValueError):
    """Invalid or inconsistent image area numbering metadata."""


def _valid_number(value) -> bool:
    return (
        type(value) is int
        and 1 <= value <= MAX_IMAGE_AREA_NUMBER
    )


def image_area_counter_key(page_number: int, image_id: str) -> str:
    if (
        not _valid_number(page_number)
        or not isinstance(image_id, str)
        or not image_id.strip()
        or len(image_id) > 512
    ):
        raise ImageAreaNumberingError(
            "Invalid image numbering scope"
        )

    return f"{page_number}:{image_id}"


def _read_counters(envelope: dict) -> dict[str, int]:
    counters = envelope.get("imageAreaCounters", {})

    if not isinstance(counters, dict):
        raise ImageAreaNumberingError(
            "Invalid image area counters"
        )

    result = {}

    for key, number in counters.items():
        if not isinstance(key, str):
            raise ImageAreaNumberingError(
                "Invalid image area counter key"
            )

        page, separator, image_id = key.partition(":")

        if (
            not separator
            or not page.isascii()
            or not page.isdigit()
            or len(page) > 16
            or page.startswith("0")
            or not _valid_number(number)
        ):
            raise ImageAreaNumberingError(
                "Invalid image area counter"
            )

        if image_area_counter_key(int(page), image_id) != key:
            raise ImageAreaNumberingError(
                "Invalid image area counter key"
            )

        result[key] = number

    return result


def _collect_areas(envelope: dict):
    """Read area identities and reject duplicate active identities."""

    seen = set()

    for index, decision in enumerate(envelope.get("decisions", [])):
        if decision.get("kind") != "image_area":
            continue

        key = image_area_counter_key(
            decision.get("pageNumber"),
            decision.get("imageId"),
        )

        area_id = decision.get("areaId")

        if (
            not isinstance(area_id, str)
            or not area_id.strip()
            or len(area_id) > 128
        ):
            raise ImageAreaNumberingError(
                "Invalid redaction area identity"
            )

        identity = (key, area_id)

        if identity in seen:
            raise ImageAreaNumberingError(
                "Duplicate active redaction area identity"
            )

        seen.add(identity)

        number = decision.get("areaNumber")

        if number is not None and not _valid_number(number):
            raise ImageAreaNumberingError(
                "Invalid redaction area number"
            )

        yield index, key, area_id, number


def _next_number(counters: dict[str, int], key: str) -> int:
    number = counters.get(key, 0) + 1

    if not _valid_number(number):
        raise ImageAreaNumberingError(
            "Image area numbering limit reached"
        )

    counters[key] = number
    return number


def _build_envelope(
    envelope: dict,
    decisions: list,
    counters: dict[str, int],
) -> dict:
    result = {
        **envelope,
        "decisions": decisions,
    }

    # Preserve the existing response shape for documents
    # that have never had any partial-image redactions.
    if counters:
        result["imageAreaCounters"] = counters
    else:
        result.pop("imageAreaCounters", None)

    return result


def normalize_saved_image_area_numbering(envelope: dict) -> dict:
    """Return a numbered view of saved state.

    Legacy decisions are assigned deterministic numbers in
    saved order. This function does not mutate its input.
    """

    counters = _read_counters(envelope)
    decisions = list(envelope.get("decisions", []))
    areas = list(_collect_areas(envelope))
    numbered = set()

    has_explicit_counters = "imageAreaCounters" in envelope

    # Reserve all existing numbers before assigning any
    # numbers to legacy areas.
    for _, key, _, number in areas:
        if number is None:
            if has_explicit_counters:
                raise ImageAreaNumberingError(
                    "Saved redaction area number is missing"
                )

            continue

        if (key, number) in numbered:
            raise ImageAreaNumberingError(
                "Duplicate redaction area number"
            )

        numbered.add((key, number))

        if has_explicit_counters:
            if number > counters.get(key, 0):
                raise ImageAreaNumberingError(
                    "Redaction area number exceeds its counter"
                )
        else:
            counters[key] = max(
                counters.get(key, 0),
                number,
            )

    for index, key, _, number in areas:
        if number is None:
            number = _next_number(counters, key)

        decisions[index] = {
            **decisions[index],
            "areaNumber": number,
        }

    return _build_envelope(
        envelope,
        decisions,
        counters,
    )


def prepare_image_area_numbering(
    previous: dict,
    incoming: dict,
) -> dict:
    """Validate and prepare numbering under the review revision lock.

    The highest allocated number cannot decrease, including
    when all active areas have been removed.
    """

    previous = normalize_saved_image_area_numbering(previous)

    previous_counters = _read_counters(previous)

    previous_numbers = {
        (key, area_id): number
        for _, key, area_id, number in _collect_areas(previous)
    }

    incoming_areas = list(_collect_areas(incoming))
    decisions = list(incoming.get("decisions", []))

    # Legacy clients do not send numbering metadata.
    # Preserve numbers for existing identities and allocate
    # new numbers for newly submitted areas.
    if "imageAreaCounters" not in incoming:
        if any(number is not None for _, _, _, number in incoming_areas):
            raise ImageAreaNumberingError(
                "Image area counters are required with explicit numbers"
            )

        counters = dict(previous_counters)

        for index, key, area_id, _ in incoming_areas:
            number = previous_numbers.get((key, area_id))

            if number is None:
                number = _next_number(counters, key)

            decisions[index] = {
                **decisions[index],
                "areaNumber": number,
            }

        return _build_envelope(
            incoming,
            decisions,
            counters,
        )

    # Updated clients submit the complete numbering state.
    counters = _read_counters(incoming)

    for key, previous_counter in previous_counters.items():
        if counters.get(key, 0) < previous_counter:
            raise ImageAreaNumberingError(
                "Image area counters cannot decrease or be removed"
            )

    seen_numbers = set()

    for _, key, area_id, number in incoming_areas:
        if number is None:
            raise ImageAreaNumberingError(
                "Redaction area number is required"
            )

        if (key, number) in seen_numbers:
            raise ImageAreaNumberingError(
                "Duplicate redaction area number"
            )

        seen_numbers.add((key, number))

        if number > counters.get(key, 0):
            raise ImageAreaNumberingError(
                "Redaction area number exceeds its counter"
            )

        previous_number = previous_numbers.get((key, area_id))

        if previous_number is not None:
            if number != previous_number:
                raise ImageAreaNumberingError(
                    "An existing redaction area cannot be renumbered"
                )

        elif number <= previous_counters.get(key, 0):
            raise ImageAreaNumberingError(
                "A previously allocated area number cannot be reused"
            )

    return _build_envelope(
        incoming,
        decisions,
        counters,
    )
