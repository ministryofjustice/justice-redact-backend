import stat

from pathlib import Path

import pytest

from app.services.document_processing_service import (
    create_processing_workspace,
)


def test_processing_attempts_have_isolated_workspaces():
    with create_processing_workspace() as first_name:
        first = Path(first_name)

        with create_processing_workspace() as second_name:
            second = Path(second_name)

            assert first != second

            first_pdf = first / "original.pdf"
            second_pdf = second / "original.pdf"

            first_pdf.write_bytes(b"first")
            second_pdf.write_bytes(b"second")

            assert first_pdf.read_bytes() == b"first"
            assert second_pdf.read_bytes() == b"second"

        assert not second.exists()
        assert first_pdf.read_bytes() == b"first"

    assert not first.exists()


def test_processing_workspace_has_private_permissions():
    with create_processing_workspace() as name:
        workspace = Path(name)

        permissions = stat.S_IMODE(
            workspace.stat().st_mode
        )

        assert permissions == 0o700


def test_processing_workspace_is_removed_after_failure():
    workspace = None

    with pytest.raises(
        RuntimeError,
        match="Synthetic processing failure",
    ):
        with create_processing_workspace() as name:
            workspace = Path(name)

            (workspace / "original.pdf").write_bytes(
                b"synthetic PDF bytes"
            )

            images = workspace / "images"
            images.mkdir()

            (images / "preview.png").write_bytes(
                b"synthetic preview bytes"
            )

            raise RuntimeError(
                "Synthetic processing failure"
            )

    assert workspace is not None
    assert not workspace.exists()
