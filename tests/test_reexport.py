import json
from hashlib import sha256
from pathlib import Path

import pytest
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from src import reexport
from src.contracts import Citation, Deck, Outline, OutlineEntry, RequestSpec, Slide
from src.render import render_deck
from src.review_context import read_review_inputs, write_review_inputs
from src.source_pdf import SelectedPdf


@pytest.fixture
def design_run(tmp_path):
    old = tmp_path / "runs" / "reviewed"
    old.mkdir(parents=True)
    manifests = tmp_path / ".review-inputs"
    manifests.mkdir()
    primary = {"id": "guide", "source": "CPG", "section": "Assessment", "pages": "3", "text": "Assessment."}
    supplement = {"id": "extra", "source": "Outside reference", "section": "Findings", "pages": "4",
                  "text": "Verified excerpt.", "kind": "supplemental", "url": "https://example.org/evidence"}
    citations = [Citation(chunk_id=c["id"], source=c["source"], section=c["section"], pages=c["pages"],
                          kind=c.get("kind", "primary"), url=c.get("url")) for c in (primary, supplement)]
    entries = [("Compare capabilities", ["First role", "Second role"]),
               ("Image and context", ["Keep the finding and its limitations."]),
               ("Readback", ["First prompt?", "Second prompt?", "Third prompt?"])]
    slides = [Slide(title=title, bullets=bullets, speaker_notes="Teaching cue.\nSecond paragraph.",
                    time_minutes=2, citations=["guide", "extra"], sources=citations) for title, bullets in entries]
    deck = Deck(title="Benchmark", slides=slides)
    source = SelectedPdf("guide.pdf", "CPG", "source-hash", (), (), "pdfium", 3, b"")
    spec = RequestSpec(topic="Benchmark", audience="Instructors", duration_minutes=6)
    outline = Outline(topic="Benchmark", entries=[
        OutlineEntry(title=title, objective="Assessment", time_minutes=2) for title, _ in entries
    ])
    render_deck(deck, old / "deck.pptx")
    write_review_inputs(manifests / "reviewed.json", old / "deck.pptx", spec=spec, outline=outline,
                        deck=deck, source=source, chunks=[[primary, supplement]] * 3)
    (old / "review_packet.md").write_text("# Review Packet: Benchmark\n\nApproved content.\n", encoding="utf-8")
    (old / "run.json").write_text(json.dumps([{"agent": "eir", "action": "full_deck_rereview_completed",
                                              "passed": 3, "reviewed": 3}]), encoding="utf-8")
    figure = tmp_path / "verified.png"
    Image.new("RGB", (32, 24), "navy").save(figure)
    image = {"slide_number": 2, "slide_title": "Image and context", "filename": figure.name,
             "sha256": sha256(figure.read_bytes()).hexdigest(), "alt_text": "Illustrative test image.",
             "credit": "The publisher, CC BY 4.0.", "source_url": "https://example.org/figure",
             "license_url": "https://creativecommons.org/licenses/by/4.0/", "changes": "Scaled proportionally."}
    image_record = tmp_path / "image.json"
    image_record.write_text(json.dumps(image), encoding="utf-8")
    return old, image_record


def test_reexport_keeps_approved_content_and_publishes_a_separate_reviewable_bundle(design_run, tmp_path):
    old, image_record = design_run
    originals = {file.name: file.read_bytes() for file in old.iterdir()}
    new = reexport.reexport_reviewed_deck(tmp_path, "reviewed", "designed", layouts={1: "comparison", 3: "readback"},
                                          image_record=image_record)
    assert {file.name: file.read_bytes() for file in old.iterdir()} == originals
    before, after = [read_review_inputs(tmp_path / ".review-inputs" / f"{path.name}.json", path / "deck.pptx")
                     for path in (old, new)]
    assert (after.spec, after.outline, after.deck, after.chunks, after.visual_reviews) == (
        before.spec, before.outline, before.deck, before.chunks, before.visual_reviews,
    )
    assert before.deck_sha256 != after.deck_sha256
    presentation = Presentation(new / "deck.pptx")
    comparison = presentation.slides[0]
    second, = [shape for shape in comparison.shapes if shape.name == "Eir teaching continuation"]
    first = comparison.placeholders[1]
    assert second.text == "Second role" and first.text == "First role"
    assert first.left + first.width <= second.left
    assert presentation.slides[2].placeholders[1].text.splitlines() == ["First prompt?", "Second prompt?", "Third prompt?"]
    picture, = [shape for shape in presentation.slides[1].shapes if shape.shape_type == MSO_SHAPE_TYPE.PICTURE]
    assert picture.image.blob == (tmp_path / "verified.png").read_bytes()
    packet = (new / "review_packet.md").read_text(encoding="utf-8")
    assert packet.startswith((old / "review_packet.md").read_text(encoding="utf-8"))
    assert "## Image credit" in packet and "https://example.org/figure" in packet
    audit = json.loads((new / "run.json").read_text(encoding="utf-8"))
    assert audit[:-1] == json.loads((old / "run.json").read_text(encoding="utf-8"))
    assert audit[-1]["source_bundle"] == "reviewed" and audit[-1]["deck_sha256"] == after.deck_sha256
    with pytest.raises(FileExistsError, match="already exists"):
        reexport.reexport_reviewed_deck(tmp_path, "reviewed", "designed")

    original_picture = picture.image.blob
    again = reexport.reexport_reviewed_deck(tmp_path, "designed", "updated-design")
    republished = Presentation(again / "deck.pptx")
    picture, = [shape for shape in republished.slides[1].shapes if shape.shape_type == MSO_SHAPE_TYPE.PICTURE]
    assert picture.image.blob == original_picture
    assert any(shape.name == "Eir teaching continuation" for shape in republished.slides[0].shapes)
    updated_packet = (again / "review_packet.md").read_text(encoding="utf-8")
    assert updated_packet.count("## Image credit") == 1


def test_reexport_rejects_an_image_on_the_wrong_slide(design_run, tmp_path):
    _, image_record = design_run
    image = json.loads(image_record.read_text(encoding="utf-8"))
    image["slide_number"] = 1
    image_record.write_text(json.dumps(image), encoding="utf-8")
    with pytest.raises(ValueError, match="does not match the approved slide title"):
        reexport.reexport_reviewed_deck(tmp_path, "reviewed", "designed", image_record=image_record)
    assert not (tmp_path / "runs" / "designed").exists()


@pytest.mark.parametrize("position", [0, -1], ids=["teaching", "references"])
def test_reexport_does_not_publish_changed_notes(design_run, tmp_path, monkeypatch, position):
    def change_notes(deck, path, **options):
        render_deck(deck, path, **options)
        edited = Presentation(Path(path))
        edited.slides[position].notes_slide.notes_text_frame.paragraphs[0].text = "Edited speaker note."
        edited.save(path)

    monkeypatch.setattr(reexport, "render_deck", change_notes)
    with pytest.raises(ValueError, match="notes or citation links changed"):
        reexport.reexport_reviewed_deck(tmp_path, "reviewed", "designed")
    assert not (tmp_path / "runs" / "designed").exists()
    assert not (tmp_path / ".review-inputs" / "designed.json").exists()
