"""Bind canonical source geometry to original PDF bytes."""

from __future__ import annotations

import hashlib

from pathlib import Path

import pymupdf

from app.services.redaction_integrity import (
    RedactionIntegrityError,
)


SOURCE_BINDING_VERSION = "rawdict-source-v1"
HASH_READ_SIZE = 1024 * 1024


def calculate_pdf_sha256(
    path: str | Path,
) -> str:
    digest = hashlib.sha256()

    with Path(path).open("rb") as source:
        while True:
            block = source.read(HASH_READ_SIZE)

            if not block:
                break

            digest.update(block)

    return digest.hexdigest()


def build_pdf_source_binding(
    *,
    document_id: str,
    pdf_path: str | Path,
) -> dict:
    return {
        "version": SOURCE_BINDING_VERSION,
        "documentId": document_id,
        "sha256": calculate_pdf_sha256(pdf_path),
        "pymupdfVersion": str(pymupdf.VersionBind),
        "mupdfVersion": str(pymupdf.VersionFitz),
        "rawdictFlags": (
            pymupdf.TEXTFLAGS_RAWDICT
            & ~pymupdf.TEXT_PRESERVE_IMAGES
        ),
        "smallGlyphHeights": True,
    }


def assert_pdf_source_binding(
    stored,
    expected: dict,
) -> None:
    if not isinstance(stored, dict):
        raise RedactionIntegrityError(
            "PDF_SOURCE_BINDING_REQUIRED"
        )

    if stored != expected:
        # Do not include original PDF hashes,
        # filenames or content in error messages.
        raise RedactionIntegrityError(
            "PDF_SOURCE_BINDING_MISMATCH"
        )


def assert_geometry_chunk_source_binding(
    chunk: dict,
    expected: dict,
) -> None:
    if not isinstance(chunk, dict):
        raise RedactionIntegrityError(
            "INVALID_GEOMETRY_CHUNK"
        )

    assert_pdf_source_binding(
        chunk.get("sourceBinding"),
        expected,
    )

    if chunk.get("document_id") != expected["documentId"]:
        raise RedactionIntegrityError(
            "GEOMETRY_CHUNK_DOCUMENT_MISMATCH"
        )
