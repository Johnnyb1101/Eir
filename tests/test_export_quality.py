from types import SimpleNamespace

import pytest
from pptx import Presentation

from src.contracts import Citation, Deck, Slide, SlideGrade
from src.packet import write_packet
from src.render import render_deck


def _deck():
    return Deck(title="Training", slides=[
        Slide(title=f"Teaching {number}", bullets=[f"Point {number}"],
              speaker_notes=f"Explain point {number}.", time_minutes=2,
              citations=["guideline"], sources=[Citation(
                  chunk_id="guideline", source="Guideline.pdf", section="Care",
                  pages=str(number), url="https://example.org/guideline")])
        for number in (1, 2)
    ])


@pytest.mark.parametrize("full_deck_review", [False, True])
def test_packet_numbers_all_teaching_slides_from_one(tmp_path, full_deck_review):
    path = tmp_path / "packet.md"
    write_packet(_deck(), [SlideGrade(passed=True)] * 2, [1, 2], path,
                 full_deck_review=full_deck_review)

    packet = path.read_text(encoding="utf-8")
    assert "## Slide 1: Teaching 1" in packet
    assert "## Slide 2: Teaching 2" in packet
    assert "## Slide 0:" not in packet
    assert "Guideline.pdf, Care, 1 ([source link](https://example.org/guideline))" in packet


def test_packet_reports_lesson_review_separately(tmp_path):
    path = tmp_path / "packet.md"
    lesson_review = SimpleNamespace(status="issues", error=None, issues=(
        SimpleNamespace(slide_number=None, category="coverage", message="Add a recap."),
        SimpleNamespace(slide_number=2, category="sequence", message="Move after practice."),
    ))
    write_packet(_deck(), [SlideGrade(passed=True)] * 2, [1, 1], path,
                 lesson_review=lesson_review)

    packet = path.read_text(encoding="utf-8")
    assert "## Whole-lesson review\n**Status:** ISSUES" in packet
    assert "- Whole lesson · coverage: Add a recap." in packet
    assert "- Slide 2 · sequence: Move after practice." in packet
    assert packet.index("## Whole-lesson review") < packet.index("## Slide 1:")


def test_pptx_keeps_teaching_content_and_adds_visible_draft_notice(tmp_path):
    path = tmp_path / "deck.pptx"
    render_deck(_deck(), path)

    slides = Presentation(path).slides
    assert len(slides) == 3
    for number in (1, 2):
        slide = slides[number - 1]
        assert slide.shapes.title.text == f"Teaching {number}"
        assert slide.placeholders[1].text == f"Point {number}"
        assert slide.notes_slide.notes_text_frame.text.startswith(f"Explain point {number}.")
        notice, = [shape for shape in slide.shapes if shape.has_text_frame
                   and "See matching review packet" in shape.text]
        assert notice.top > slide.placeholders[1].top + slide.placeholders[1].height
        assert notice.text == "Draft · See matching review packet"
        assert notice.text_frame.paragraphs[0].runs[0].font.size.pt == 12
    refs = slides[-1]
    assert "See matching review packet" in " ".join(shape.text for shape in refs.shapes
                                                        if shape.has_text_frame)
    assert [run.hyperlink.address for paragraph in refs.placeholders[1].text_frame.paragraphs
            for run in paragraph.runs if run.hyperlink.address] == ["https://example.org/guideline"]
