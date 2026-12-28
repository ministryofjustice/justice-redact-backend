from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pymupdf
import pytest

from app.services import evaluation_capture as capture
from justice_redact.detection.document_session import DocumentDetectionSession
from justice_redact.detection.runtime import DetectionRuntime
from justice_redact.detection.settings import RuntimeContext
from justice_redact.detection.policy_registry import get_settings
from justice_redact.pdf_handler.extractor.extract_document import extract_document


def test_actual_installed_model_commit_is_immutable_git_sha():
    # The production container installs the pinned VCS dependency, not an
    # editable checkout. This test also catches missing build provenance.
    sha = capture.installed_model_commit()
    assert len(sha) == 40
    assert all(c in "0123456789abcdef" for c in sha)


def test_commit_capture_rejects_missing_vcs_metadata(monkeypatch):
    installed = capture.distribution("justice-redact")
    fake = MagicMock()
    fake.locate_file.side_effect = installed.locate_file
    fake.read_text.return_value = "{}"
    monkeypatch.setattr(capture, "distribution", lambda name: fake)
    with pytest.raises(RuntimeError, match="COMMIT_PROVENANCE_UNAVAILABLE"):
        capture.installed_model_commit()


@pytest.mark.parametrize("doc_type", ["nomis", "dps", "dps_multi"])
def test_resolved_configuration_matches_processing_runtime(doc_type):
    settings = get_settings(doc_type)
    runtime = DetectionRuntime(
        settings=settings,
        context=RuntimeContext(subject_names=["Synthetic Test"], other_phrases=["example"]),
        analyzer_engine=None,
    )
    session = DocumentDetectionSession(runtime, 102)
    config = capture.capture_model_configuration(runtime, session)
    assert config["document_settings"]["doc_type"] == doc_type
    assert config["document_settings"]["presidio_model_config"] == settings.presidio_model_config
    assert config["detection"]["max_core_pages"] == 100
    assert config["detection"]["max_core_chars"] == 200000
    for label, policy in config["resolved_section_policies"].items():
        assert policy["analyser_allow_list"] == [
            *settings.policy_for(label).allow_list, *runtime.subject_allow_list,
        ]
        assert policy["postprocessor_allow_list"] == settings.resolved_allow_list(label, runtime.context)
    # Must be JSON-serialisable as stored in RDS.
    import json
    json.dumps(config, allow_nan=False)


def test_page_capture_preserves_table_cell_offsets_unicode_and_blank_page(tmp_path):
    source = tmp_path / "synthetic.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 40), "Café example", fontsize=11)
        for x in (40, 140, 240):
            page.draw_line((x, 80), (x, 140))
        for y in (80, 110, 140):
            page.draw_line((40, y), (240, y))
        page.insert_text((50, 100), "First", fontsize=10)
        page.insert_text((150, 100), "Second", fontsize=10)
        page.insert_text((50, 130), "Example", fontsize=10)
        page.insert_text((150, 130), "Value", fontsize=10)
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 20), False)
        pixmap.clear_with(128)
        page.insert_image(pymupdf.Rect(40, 200, 80, 240), pixmap=pixmap)
        pdf.new_page()
        pdf.save(source)
    document = extract_document(source)
    rows = capture.capture_page_inputs(source, document, "dps_multi", lambda: None)
    assert [row["page_number"] for row in rows] == [1, 2]
    assert "Café example" in rows[0]["page_text"]
    assert rows[1]["page_text"] == rows[1]["detector_page_text"] == ""
    assert rows[1]["source_items"] == []
    assert rows[0]["page_metadata"]["width"] > 0
    assert rows[0]["page_metadata"]["height"] > 0
    assert len(rows[0]["page_metadata"]["images"]) == 1
    assert rows[0]["page_metadata"]["images"][0]["bbox"]["x0"] == 40
    assert rows[0]["page_metadata"]["images"][0]["image_id"] == document.pages[0].images[0].image_id
    assert rows[1]["page_metadata"]["images"] == []

    assert rows[0]["nomis_module_label"] is None
    cells = [item for item in rows[0]["source_items"] if item["source_type"] == "table_cell"]
    assert cells
    assert {item["text"].strip() for item in cells} >= {"First", "Second", "Example", "Value"}
    for item in rows[0]["source_items"]:
        if item["detector_start"] is not None:
            assert rows[0]["detector_page_text"][item["detector_start"]:item["detector_end"]] == item["text"]


def test_stale_owner_cannot_stage_pages(monkeypatch):
    session = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = None
    monkeypatch.setattr(capture, "SessionLocal", lambda: session)
    session.__enter__.return_value = session
    assert not capture.stage_processing_pages("doc", "job", "stale", [])
    assert session.execute.call_count == 1
    session.commit.assert_not_called()


def test_incomplete_page_sequence_cannot_be_promoted():
    session = MagicMock()
    session.execute.return_value.one.return_value = (2, 1, 3)
    with pytest.raises(ValueError, match="PAGE_SEQUENCE_INCOMPLETE"):
        capture.promote_processing_result(
            session, SimpleNamespace(document_id="doc"), "job", "claim",
            {"summary": {"totalPages": 3}}, datetime.now(timezone.utc), {},
        )
    session.add.assert_not_called()
    session.flush.assert_not_called()
