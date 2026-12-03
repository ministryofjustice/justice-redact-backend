import hashlib

import pytest

from app.services.pdf_source_integrity import (
    assert_geometry_chunk_source_binding,
    assert_pdf_source_binding,
    build_pdf_source_binding,
    calculate_pdf_sha256,
)
from app.services.redaction_integrity import (
    RedactionIntegrityError,
)


DOCUMENT_ID = "document_1"


def make_source(tmp_path):
    path = tmp_path / "original.pdf"
    path.write_bytes(b"synthetic original PDF bytes")

    return path


def make_binding(path):
    return build_pdf_source_binding(
        document_id=DOCUMENT_ID,
        pdf_path=path,
    )


def test_streaming_sha256_matches_standard_hash(tmp_path):
    path = tmp_path / "original.pdf"

    data = b"A" * (2 * 1024 * 1024 + 17)
    path.write_bytes(data)

    assert calculate_pdf_sha256(path) == (
        hashlib.sha256(data).hexdigest()
    )


def test_identical_original_bytes_pass(tmp_path):
    path = make_source(tmp_path)

    assert_pdf_source_binding(
        make_binding(path),
        make_binding(path),
    )


def test_modified_original_bytes_are_rejected(tmp_path):
    path = make_source(tmp_path)
    stored = make_binding(path)

    path.write_bytes(b"changed original PDF bytes")

    with pytest.raises(
        RedactionIntegrityError,
        match="PDF_SOURCE_BINDING_MISMATCH",
    ):
        assert_pdf_source_binding(
            stored,
            make_binding(path),
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", "unknown"),
        ("documentId", "other_document"),
        ("sha256", "incorrect"),
        ("pymupdfVersion", "different"),
        ("mupdfVersion", "different"),
        ("rawdictFlags", -1),
        ("smallGlyphHeights", False),
    ],
)
def test_inconsistent_extraction_contract_is_rejected(
    tmp_path,
    field,
    value,
):
    binding = make_binding(make_source(tmp_path))

    changed = {
        **binding,
        field: value,
    }

    with pytest.raises(
        RedactionIntegrityError,
        match="PDF_SOURCE_BINDING_MISMATCH",
    ):
        assert_pdf_source_binding(changed, binding)


@pytest.mark.parametrize(
    "stored",
    [None, [], "legacy"],
)
def test_missing_source_binding_is_rejected(
    tmp_path,
    stored,
):
    binding = make_binding(make_source(tmp_path))

    with pytest.raises(
        RedactionIntegrityError,
        match="PDF_SOURCE_BINDING_REQUIRED",
    ):
        assert_pdf_source_binding(stored, binding)


def test_geometry_chunk_requires_matching_document(
    tmp_path,
):
    binding = make_binding(make_source(tmp_path))

    with pytest.raises(
        RedactionIntegrityError,
        match="GEOMETRY_CHUNK_DOCUMENT_MISMATCH",
    ):
        assert_geometry_chunk_source_binding(
            {
                "document_id": "other_document",
                "sourceBinding": binding,
            },
            binding,
        )


def test_geometry_chunk_requires_matching_source(
    tmp_path,
):
    binding = make_binding(make_source(tmp_path))

    with pytest.raises(
        RedactionIntegrityError,
        match="PDF_SOURCE_BINDING_MISMATCH",
    ):
        assert_geometry_chunk_source_binding(
            {
                "document_id": DOCUMENT_ID,
                "sourceBinding": {
                    **binding,
                    "sha256": "incorrect",
                },
            },
            binding,
        )


def test_valid_geometry_chunk_is_accepted(tmp_path):
    binding = make_binding(make_source(tmp_path))

    assert_geometry_chunk_source_binding(
        {
            "document_id": DOCUMENT_ID,
            "sourceBinding": binding,
        },
        binding,
    )
