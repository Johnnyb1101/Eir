from io import BytesIO
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest
from pptx import Presentation

from src import llm, ui_jobs
from src.contracts import Outline, OutlineEntry, RequestSpec
from src.pipeline import OutlineEvidence, PreparedOutline, TeachingPointEvidence
from src.source_pdf import UploadedSource


APP = Path(__file__).resolve().parents[1] / "app.py"
PDF_MIME = "application/pdf"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


@pytest.fixture
def application(monkeypatch, tmp_path):
    streamlit = pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    streamlit.cache_resource.clear()
    monkeypatch.setitem(llm.config, "source_folder", str(tmp_path))
    monkeypatch.setitem(llm.config, "visual", None)
    yield AppTest.from_file(str(APP), default_timeout=10)
    streamlit.cache_resource.clear()


def field(widgets, label):
    return next(widget for widget in widgets if widget.label == label)


def fill_request(app):
    field(app.text_input, "Topic").set_value("Assessment training")
    field(app.text_input, "Audience").set_value("New staff")
    field(app.number_input, "Duration in minutes").set_value(2)


def test_app_submits_uploaded_primary_and_mixed_references(application, monkeypatch, tmp_path):
    library = tmp_path / "library.pdf"
    library.touch()
    manager = Mock()
    manager.active_id.return_value = None
    manager.history.return_value = ()
    manager.start.return_value = "test-run"
    manager.snapshot.side_effect = KeyError
    monkeypatch.setattr(ui_jobs, "RunManager", lambda _, **_options: manager)
    app = application.run()
    fill_request(app)
    primary = ("course.pptx", b"primary bytes", PPTX_MIME)
    supporting = ("handout.pdf", b"reference bytes", PDF_MIME)
    field(app.file_uploader, "Upload primary source").set_value(primary)
    field(app.file_uploader, "Upload supporting references").set_value([supporting])
    field(app.selectbox, "Primary source from library").set_value(library)
    field(app.multiselect, "Supporting references from library").set_value([library])
    field(app.button, "Create outline").click().run()
    manager.start.assert_not_called()
    assert any("Use one primary source" in warning.value for warning in app.warning)

    field(app.selectbox, "Primary source from library").set_value(None)
    field(app.button, "Create outline").click().run()
    manager.start.assert_called_once()
    assert manager.start.call_args.kwargs == {
        "source_path": UploadedSource(*primary[:2]),
        "source_extractor": "auto",
        "reference_bundle_id": None,
        "reference_paths": (library, UploadedSource(*supporting[:2])),
    }
    assert field(app.file_uploader, "Upload primary source").value is None
    assert not field(app.file_uploader, "Upload supporting references").value
    assert not app.exception


def test_app_can_confirm_a_gap_and_mark_the_slide_reviewed(application, monkeypatch, tmp_path):
    manager = ui_jobs.RunManager(tmp_path / "output")
    monkeypatch.setattr(ui_jobs, "RunManager", lambda _, **_options: manager)
    objective = "Describe how to assess the scene."
    point = "Check the scene before approaching a casualty."

    def prepare(spec, feedback, *, selected_source, supplemental):
        assert selected_source.filename == "training.pptx"
        entry = OutlineEntry(title="Assessment", objective=objective, time_minutes=2, required_points=[point])
        evidence = OutlineEvidence(
            "UNSOURCED", (), (), (),
            teaching_points=(TeachingPointEvidence(point, gap="Check against the guideline."),
                             TeachingPointEvidence(objective)),
            primary_gap=True,
        )
        return PreparedOutline(Outline(topic=spec.topic, entries=[entry]), (evidence,), ([],),
                               pinned_source=True, evidence_checked=True)

    monkeypatch.setattr(ui_jobs, "prepare_outline", prepare)
    presentation = Presentation()
    presentation.slides.add_slide(presentation.slide_layouts[5]).shapes.title.text = "Assessment training"
    content = BytesIO()
    presentation.save(content)
    try:
        app = application.run()
        fill_request(app)
        field(app.file_uploader, "Upload primary source").set_value(("training.pptx", content.getvalue(), PPTX_MIME))
        field(app.button, "Create outline").click().run()
        run_id = app.session_state.selected_run_id
        deadline = monotonic() + 5
        while monotonic() < deadline and manager.snapshot(run_id).status == "outlining":
            sleep(0.01)
        snapshot = manager.snapshot(run_id)
        assert snapshot.status == "awaiting_approval", snapshot.message
        app.run()
        assert field(app.button, "Generate PowerPoint").disabled
        assert any("Resolve 1 evidence gap" in element.value for element in app.warning)
        assert any("[Review slide 1](#outline-slide-1)" in element.value for element in app.markdown)
        assert not any(button.label == "Check this page" for button in app.button)

        field(app.button, "Correct as written").click().run()
        assert manager.snapshot(run_id).sources[0].teaching_points[0].confirmed
        assert not field(app.button, "Generate PowerPoint").disabled
        field(app.checkbox, "Reviewed").check().run()
        assert 1 in manager.snapshot(run_id).reviewed_slides
        assert field(app.checkbox, "Reviewed").value
        assert not app.exception
    finally:
        manager._executor.shutdown(wait=True)


def test_app_passes_only_the_visuals_approved_for_reuse(application, monkeypatch):
    image = BytesIO()
    Image.new("RGB", (16, 16), "navy").save(image, format="PNG")
    candidates = tuple(
        SimpleNamespace(
            id=f"candidate-{number}", slide_number=number, source_name="training.pptx",
            source_location=f"Slide {number + 3}", description=f"Diagram {number}",
            preview=image.getvalue(), findings=("Compare labels with the source.",),
            uncertainties=(), reuse_status="Permission to reuse needs confirmation.",
        )
        for number in (1, 2)
    )
    manager = Mock()
    manager.active_id.return_value = None
    manager.history.return_value = ()
    manager.snapshot.return_value = ui_jobs.RunSnapshot(
        "review-run", RequestSpec(topic="Assessment", audience="New staff", duration_minutes=4),
        status="awaiting_approval", total_slides=2,
        outline=Outline(topic="Assessment", entries=[
            OutlineEntry(title=title, objective=title, time_minutes=2) for title in ("Explain", "Practice")
        ]),
        visual_candidates=candidates,
    )
    monkeypatch.setattr(ui_jobs, "RunManager", lambda _, **_options: manager)
    application.session_state.selected_run_id = "review-run"
    app = application.run()
    assert not app.exception
    assert any(element.value == "training.pptx · Slide 4" for element in app.text)
    assert any(element.value == "Permission to reuse needs confirmation." for element in app.caption)
    assert len(app.get("image")) == 2
    choices = [box for box in app.checkbox if box.label.startswith("Include this visual.")]
    assert len(choices) == 2
    choices[1].check()
    field(app.button, "Generate PowerPoint").click().run()
    manager.approve.assert_called_once_with("review-run", 1, visual_selections=("candidate-2",))
    assert not app.exception
