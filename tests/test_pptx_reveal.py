import pytest
from pptx import Presentation

from src.contracts import Citation, Deck, Slide
from src.pptx_reveal import validate_reveal_timing
from src.render import render_deck


def _deck():
    source = Citation(chunk_id="guide", source="Field guide", section="Handoff", pages="3")
    return Deck(title="Training", slides=[
        Slide(title=f"Checkpoint {i}", reveal_prompts=["What changed?", "Who needs the update?",
                                                       "What should the receiver repeat?"],
              bullets=["The recorded observation.", "The receiving team.", "The next action."],
              time_minutes=1, speaker_notes="Take the answers in order.",
              citations=["guide"], sources=[source]) for i in (1, 2)
    ])


def test_appear_sequence_targets_editable_answers_in_order(tmp_path):
    deck = _deck()
    path = tmp_path / "reveal.pptx"
    render_deck(deck, path, layouts={2: "readback"})
    slides = Presentation(path).slides
    for index, lesson in enumerate(deck.slides):
        slide = slides[index]
        shapes = {shape.name: shape for shape in slide.shapes}
        assert slide.placeholders[1].name == "Eir reveal question 1"
        answers = []
        for n, (prompt, answer) in enumerate(zip(lesson.reveal_prompts, lesson.bullets), start=1):
            assert shapes[f"Eir reveal question {n}"].text == prompt
            shape = shapes[f"Eir reveal answer {n}"]
            assert shape.text == answer
            answers.append(shape.shape_id)
        assert validate_reveal_timing(slide, answers)
        assert not validate_reveal_timing(slide, answers[::-1])
        assert not validate_reveal_timing(slide, [])
        gates = slide._element.xpath(".//p:stCondLst/p:cond[@delay='indefinite']")
        assert len(gates) == len(answers)
        gates[0].set("delay", "0")
        assert not validate_reveal_timing(slide, answers)
    assert validate_reveal_timing(slides[-1], [])
    for slide in slides:
        band, = [shape for shape in slide.shapes if shape.name == "Eir title band"]
        assert str(band.fill.fore_color.rgb) == "112D40"
        assert str(slide.background.fill.fore_color.rgb) == "DCECED"


def test_reveal_refuses_conflicting_layout_or_unreadable_text(tmp_path):
    deck = _deck()
    path = tmp_path / "oversize.pptx"
    with pytest.raises(ValueError, match="incompatible"):
        render_deck(deck, path, layouts={2: "comparison"})
    deck.slides[1].bullets[1] = "Long answer. " * 200
    with pytest.raises(ValueError, match="exceed the available slide space"):
        render_deck(deck, path)
    assert not path.exists()
