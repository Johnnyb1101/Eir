from pathlib import Path

import pytest

from src import pipeline, ui_jobs
from src.agents import critic, deck_review, outliner, writer
from src.contracts import Deck, OutlineEntry, RequestSpec, Slide, SlideGrade
from src.review_context import read_review_inputs
from src.source_pdf import SelectedPdf, SourcePage


SPEC = RequestSpec(topic="Assessment", audience="Instructors", duration_minutes=2)
ENTRY = OutlineEntry(title="Finding and assessment", objective="Connect the finding to the assessment",
                     time_minutes=2, required_points=["Identify the example finding"])
PAGE = SourcePage("guide-s1", 1, "Findings", "Example finding goes here.", "Example finding goes here.")
EXTRA = SourcePage("guide-s2", 2, "Assessment", "Connect the finding to the assessment.", "Assessment.")
SOURCE = SelectedPdf("guide.pdf", "Example guideline", "fingerprint", (PAGE, EXTRA), (), "pdfium", 2, b"")


def check(number, page, quote):
    return outliner.PointCheck(point_number=number, gap="", passages=[
        outliner.Passage(chunk_id=page, quote=quote),
    ])


def assessment(*rows):
    return outliner.EntryChecks(checks=list(rows))


def planned(*rows):
    return outliner.GroundedOutline(topic=SPEC.topic, entries=[ENTRY], coverage=[assessment(*rows)])


def passing_lesson_review(_deck, _outline, *, audience, teaching_instructions, figure_credits):
    assert audience == SPEC.audience
    return deck_review.LessonReview("passed")


@pytest.mark.parametrize(("requirement", "conflict", "blocked"), [
    ("background", "", False),
    ("complementary_guidance", "", False),
    ("cpg_guidance", "", True),
    ("complementary_guidance", "The sources give incompatible directions for the same role.", True),
])
def test_outline_uses_applicable_source_for_each_point(monkeypatch, requirement, conflict, blocked):
    supplement = dict(SOURCE.as_evidence(PAGE), id="reference-s1", source="Reference", kind="supplemental",
                      document_sha256="a" * 64)
    row = check(1, supplement["id"], "Example finding")
    row.source_requirement = requirement
    row.gap = conflict
    objective = row.model_copy(update={"point_number": 2})
    monkeypatch.setattr(outliner, "generate", lambda *args, **kwargs: planned(row, objective))
    prepared = pipeline.prepare_outline(SPEC, selected_source=SOURCE, supplemental=[supplement])
    evidence = prepared.evidence[0]
    assert evidence.blocked is blocked
    assert evidence.primary_gap is (requirement == "cpg_guidance")
    if conflict:
        assert evidence.teaching_points[0].gap == conflict
    if not blocked:
        assert prepared.chunks[0] == [supplement]
        assert evidence.supplemental[0].excerpt == "Example finding"
        assert not evidence.retrieved


@pytest.mark.parametrize("rows", [
    [check(1, PAGE.id, "Example finding")],
    [check(1, PAGE.id, "Example finding"), check(2, "wrong-page", "Connect the finding")],
    [check(1, PAGE.id, "Invented text"), check(2, EXTRA.id, "Connect the finding")],
    [check(1, PAGE.id, "Example finding"), check(1, PAGE.id, "Example finding"),
     check(2, EXTRA.id, "Connect the finding")],
])
def test_missing_or_unverified_support_blocks_writing(monkeypatch, rows):
    monkeypatch.setattr(outliner, "generate", lambda *args, **kwargs: planned(*rows))
    prepared = pipeline.prepare_outline(SPEC, selected_source=SOURCE)
    assert prepared.evidence_checked and prepared.evidence[0].blocked
    with pytest.raises(ValueError, match="Resolve the outline evidence gaps"):
        pipeline.build_deck(prepared)


def test_selected_run_approves_only_after_page_check_and_saves_lesson_review(monkeypatch, tmp_path):
    first = check(1, PAGE.id, "Example finding")
    objective = check(2, EXTRA.id, "Connect the finding to the assessment")
    monkeypatch.setattr(outliner, "generate", lambda *args, **kwargs: planned(first))
    monkeypatch.setattr(outliner, "check_entry", lambda entry, chunks: assessment(first, objective))
    monkeypatch.setattr(ui_jobs, "read_selected_pdf", lambda *args, **kwargs: SOURCE)
    monkeypatch.setattr(writer, "write_slide", lambda entry, chunks, *args, **kwargs: Slide(
        title=entry.title, bullets=["Example finding"], speaker_notes="Connect the finding to the assessment.",
        time_minutes=entry.time_minutes, citations=[chunk["id"] for chunk in chunks],
    ))
    monkeypatch.setattr(critic, "critique_slide", lambda *args, **kwargs: SlideGrade(passed=True))
    monkeypatch.setattr(deck_review, "review_lesson", passing_lesson_review)
    manager = ui_jobs.RunManager(tmp_path)
    try:
        run_id = manager.start(SPEC, source_path=Path(SOURCE.filename), source_extractor="pdfium")
        manager._executor.submit(lambda: None).result(timeout=5)
        revision = manager.snapshot(run_id).revision
        with pytest.raises(ui_jobs.RunConflict, match="Resolve the outline evidence gaps"):
            manager.approve(run_id, revision)
        manager.add_outline_pages(run_id, revision, 1, (2,))
        manager._executor.submit(lambda: None).result(timeout=5)
        ready = manager.snapshot(run_id)
        assert ready.revision == revision + 1 and not ready.outline_blocked
        assert [source.pages for source in ready.sources[0].retrieved] == ["1", "2"]
        manager.approve(run_id, ready.revision)
        manager._executor.submit(lambda: None).result(timeout=5)
        saved = manager.snapshot(run_id)
        assert saved.lesson_review.status == "passed" and saved.artifacts.deck.is_file()
        assert saved.rereview_available
        assert "Whole-lesson review" in saved.artifacts.packet.read_text(encoding="utf-8")
    finally:
        manager._executor.shutdown(wait=True)


def test_passing_title_repair_preserves_objective_and_saves_a_matching_outline(monkeypatch, tmp_path):
    first = check(1, PAGE.id, "Example finding")
    objective = check(2, EXTRA.id, "Connect the finding to the assessment")
    monkeypatch.setattr(outliner, "generate", lambda *args, **kwargs: planned(first, objective))
    monkeypatch.setattr(ui_jobs, "read_selected_pdf", lambda *args, **kwargs: SOURCE)
    monkeypatch.setattr(writer, "write_slide", lambda entry, chunks, *args, **kwargs: Slide(
        title=entry.title, bullets=["Example finding"], speaker_notes="Connect the finding to the assessment.",
        time_minutes=entry.time_minutes, citations=[chunk["id"] for chunk in chunks],
    ))
    safe_title = "Assessment of a finding"

    def grade(slide, entry, *args, **kwargs):
        assert slide.title == entry.title and entry.objective == ENTRY.objective
        if entry.title == safe_title:
            return SlideGrade(passed=True)
        return SlideGrade(passed=False, problems=["Narrow the title."])

    monkeypatch.setattr(critic, "critique_slide", grade)
    monkeypatch.setattr(deck_review, "review_lesson", passing_lesson_review)
    manager = ui_jobs.RunManager(tmp_path)
    try:
        run_id = manager.start(SPEC, source_path=Path(SOURCE.filename), source_extractor="pdfium")
        manager._executor.submit(lambda: None).result(timeout=5)
        manager.approve(run_id, manager.snapshot(run_id).revision)
        manager._executor.submit(lambda: None).result(timeout=5)
        original = manager.snapshot(run_id)
        manager.repair_slide(run_id, original.revision, 1, revised_title="Another unsafe title")
        manager._executor.submit(lambda: None).result(timeout=5)
        rejected = manager.snapshot(run_id)
        assert rejected.outline == original.outline and rejected.artifacts == original.artifacts
        manager.repair_slide(run_id, rejected.revision, 1, revised_title=safe_title)
        manager._executor.submit(lambda: None).result(timeout=5)
        saved = manager.snapshot(run_id)
        manifest = tmp_path / ".review-inputs" / f"{saved.artifacts.deck.parent.name}.json"
        inputs = read_review_inputs(manifest, saved.artifacts.deck)
        assert not saved.flags and saved.artifacts != original.artifacts
        assert inputs.outline.entries == [ENTRY.model_copy(update={"title": safe_title})]
        assert inputs.deck.slides[0].title == safe_title
    finally:
        manager._executor.shutdown(wait=True)


def test_notes_only_repair_reviews_the_original_visible_content(monkeypatch):
    current = Slide(title=ENTRY.title, bullets=["Example finding"], speaker_notes="Repeated notes.",
                    time_minutes=ENTRY.time_minutes, citations=[PAGE.id])
    draft = pipeline.DeckDraft(Deck(title=SPEC.topic, slides=[current]), [SlideGrade(passed=True)], [1], ())
    monkeypatch.setattr(writer, "write_slide", lambda *args, **kwargs: Slide(
        title="Different title", bullets=["Broader statement"], speaker_notes="Shorter notes.",
        time_minutes=3, citations=[EXTRA.id],
    ))

    def grade(slide, *_args, **_kwargs):
        assert (slide.title, slide.bullets, slide.time_minutes) == (current.title, current.bullets, current.time_minutes)
        assert slide.citations == [PAGE.id, EXTRA.id]
        return SlideGrade(passed=True)

    monkeypatch.setattr(critic, "critique_slide", grade)
    revised, result = pipeline.repair_draft_slide(
        draft, ENTRY, 0, [SOURCE.as_evidence(PAGE), SOURCE.as_evidence(EXTRA)],
        correction="Remove the repetition.", attempt=2, notes_only=True,
    )
    assert result.passed and revised.deck.slides[0].speaker_notes == "Shorter notes."
    assert current.speaker_notes == "Repeated notes."
