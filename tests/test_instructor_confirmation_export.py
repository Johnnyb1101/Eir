from io import BytesIO
import json

from PIL import Image
from pptx import Presentation
from pptx.util import Inches
import pytest

from src import llm
from src.agents import critic, deck_review, outliner, writer
from src.contracts import InstructorConfirmedSlide, OutlineEntry, RequestSpec, SlideGrade
from src.reexport import reexport_reviewed_deck
from src.review_context import read_review_inputs
from src.source_pdf import UploadedSource
from src.ui_jobs import RunConflict, RunManager


def test_instructor_confirmed_points_and_approved_picture_survive_export_and_reexport(tmp_path, monkeypatch):
    point = "Label this as a practice example."
    entry = OutlineEntry(title="Practice case labeling", objective="Distinguish practice from live work.",
                         required_points=[point], time_minutes=2)
    source = Presentation()
    source.slides.add_slide(source.slide_layouts[5]).shapes.title.text = entry.title
    picture_slide = source.slides.add_slide(source.slide_layouts[6])
    image = BytesIO()
    Image.new("RGB", (100, 80), "teal").save(image, format="PNG")
    picture_slide.shapes.add_picture(image, Inches(1), Inches(1))
    source_bytes = BytesIO()
    source.save(source_bytes)
    upload = UploadedSource("Practice labels.pptx", source_bytes.getvalue())
    monkeypatch.setitem(llm.config, "provider", "ollama")
    monkeypatch.setattr(outliner, "outline_deck", lambda spec, *_: outliner.GroundedOutline(
        topic=spec.topic, entries=[entry], coverage=[outliner.EntryChecks(checks=[
            outliner.PointCheck(point_number=n, gap="No primary passage was found.", passages=[])
            for n in (1, 2)
        ])],
    ))

    def write(outline_entry, chunks, *_args, confirmed_points, **_kwargs):
        assert chunks == [] and confirmed_points == (point, entry.objective)
        return InstructorConfirmedSlide(title=outline_entry.title, bullets=[point], time_minutes=2,
                                        speaker_notes="Ask learners for an example.", citations=[])

    monkeypatch.setattr(writer, "write_slide", write)
    monkeypatch.setattr(critic, "critique_slide", lambda *_a, **_k: SlideGrade(passed=True))
    monkeypatch.setattr(deck_review, "review_lesson", lambda *_a, **_k: deck_review.LessonReview("passed"))
    manager = RunManager(tmp_path)
    try:
        run_id = manager.start(RequestSpec(topic="Practice labeling", audience="New instructors", duration_minutes=2),
                               source_path=upload, source_extractor="auto")
        manager._executor.submit(lambda: None).result(timeout=5)
        before = manager.snapshot(run_id)
        assert before.evidence_gap_count == 2
        manager.mark_slide_reviewed(run_id, before.revision, 1)
        assert manager.snapshot(run_id).reviewed_slides == (1,)
        with pytest.raises(RunConflict, match="evidence gaps"):
            manager.approve(run_id, before.revision)

        manager.confirm_point(run_id, before.revision, 1, 1)
        partially_confirmed = manager.snapshot(run_id)
        assert partially_confirmed.evidence_gap_count == 1
        with pytest.raises(RunConflict, match="outline has changed"):
            manager.confirm_point(run_id, before.revision, 1, 2)
        manager.confirm_point(run_id, partially_confirmed.revision, 1, 2)
        ready = manager.snapshot(run_id)
        assert ready.evidence_gap_count == 0
        visual, = ready.visual_candidates
        assert visual.source_location == "Slide 2"
        assert visual.preview == image.getvalue()
        manager.approve(run_id, ready.revision, visual_selections=[visual.id])
        manager._executor.submit(lambda: None).result(timeout=10)
        exported = manager.snapshot(run_id)
        assert exported.status == "completed" and exported.rereview_available
    finally:
        manager._executor.shutdown(wait=True)

    path = exported.artifacts.deck
    reviewed = read_review_inputs(tmp_path / ".review-inputs" / f"{run_id}.json", path)
    assert reviewed.instructor_confirmations == ((point, entry.objective),)
    assert reviewed.deck.slides[0].citations == []
    assert entry.objective in reviewed.deck.slides[0].speaker_notes
    assert "**Instructor confirmed:**" in exported.artifacts.packet.read_text(encoding="utf-8")
    audit = json.loads(exported.artifacts.log.read_text(encoding="utf-8"))
    assert [row["wording"] for row in audit if row.get("action") == "teaching_point_confirmed"] == [point, entry.objective]

    result = reexport_reviewed_deck(tmp_path, run_id, "redesigned")
    reexported = read_review_inputs(tmp_path / ".review-inputs" / "redesigned.json", result / "deck.pptx")
    assert reexported.instructor_confirmations == reviewed.instructor_confirmations
    assert reexported.deck == reviewed.deck
