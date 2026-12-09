"""Portable, data-only review context bound to one exported presentation."""
from dataclasses import asdict, dataclass
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import BadZipFile

from pptx import Presentation
from lxml.etree import XMLSyntaxError

from src.contracts import Citation, Deck, Outline, RequestSpec
from src.pptx_reveal import validate_reveal_timing
from src.source_pdf import SelectedPdf
from src.visual_extract import PageReview


class ReviewInputsError(ValueError):
    pass


@dataclass(frozen=True)
class ReviewInputs:
    spec: RequestSpec
    outline: Outline
    deck: Deck
    source: SelectedPdf
    chunks: tuple
    visual_reviews: tuple[PageReview, ...]
    deck_sha256: str
    guidance: tuple[dict, ...] = ()
    instructor_confirmations: tuple[tuple[str, ...], ...] = ()


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _require(condition):
    if not condition:
        raise ReviewInputsError("Review inputs are invalid or stale. Export the deck and review inputs again.")


def _text(value, *, empty=False):
    _require(isinstance(value, str) and (empty or bool(value.strip())))


def _validate_reference(chunk):
    if not chunk["id"].startswith("reference-"):
        _text(chunk.get("url"))
        _require(chunk["url"].startswith("https://"))
        return
    fingerprint = chunk.get("document_sha256")
    _require(isinstance(fingerprint, str) and re.fullmatch(r"[a-f0-9]{64}", fingerprint) is not None)
    page = chunk["pages"]
    _require(re.fullmatch(r"[1-9][0-9]*", page) is not None)
    _require(chunk["id"] == f"reference-{fingerprint}-s{page}" and not chunk.get("url"))
    _require("text_sha256" in chunk)


def _validate_primary(chunk, source):
    _require(chunk["source"] == source.title and bool(chunk["pages"].strip()))
    _require(not chunk.get("url") and "document_sha256" not in chunk)


def _validate_chunk(chunk):
    _require(isinstance(chunk, dict))
    for key in ("id", "source", "text", "section", "pages"):
        _text(chunk[key], empty=key in {"section", "pages"})
    if "text_sha256" in chunk:
        _require(chunk["text_sha256"] == sha256(chunk["text"].encode("utf-8")).hexdigest())


def _validate(payload, deck_bytes):
    _require(payload["version"] == 1)
    _require(payload["deck_sha256"] == sha256(deck_bytes).hexdigest())
    _require(payload["chunks_sha256"] == _digest(payload["chunks"]))
    spec = RequestSpec.model_validate(payload["spec"], strict=True)
    outline = Outline.model_validate(payload["outline"], strict=True)
    deck = Deck.model_validate(payload["deck"], strict=True)
    metadata = payload["source"]
    _require(set(metadata) == {"filename", "title", "sha256", "warnings", "extractor", "page_count"})
    for key in ("filename", "title", "sha256"):
        _text(metadata[key])
    _require(metadata["extractor"] in {"pypdf", "pdfium", "pptx"})
    _require(type(metadata["page_count"]) is int and metadata["page_count"] > 0)
    _require(isinstance(metadata["warnings"], list))
    for warning in metadata["warnings"]:
        _text(warning)
    source = SelectedPdf(**{**metadata, "warnings": tuple(metadata["warnings"])}, pages=(), pdf_bytes=b"")
    guidance = payload.get("guidance", [])
    _require(isinstance(guidance, list))
    by_guidance_id = {}
    for chunk in guidance:
        _validate_chunk(chunk)
        _require(chunk.get("kind", "primary") == "primary")
        _validate_primary(chunk, source)
        _require(chunk["id"] not in by_guidance_id)
        by_guidance_id[chunk["id"]] = chunk
    chunks = payload["chunks"]
    _require(isinstance(chunks, list) and len(chunks) == len(deck.slides) == len(outline.entries))
    confirmations = payload.get("instructor_confirmations", [[] for _ in deck.slides])
    _require(isinstance(confirmations, list) and len(confirmations) == len(deck.slides))
    legacy_guidance = {}
    for slide, entry, group, confirmed in zip(deck.slides, outline.entries, chunks, confirmations, strict=True):
        _require(slide.reveal_prompts == entry.reveal_prompts)
        allowed_points = {*entry.required_points, entry.objective, *entry.reveal_prompts}
        _require(isinstance(confirmed, list) and all(isinstance(point, str) and point in allowed_points
                                                     for point in confirmed) and len(set(confirmed)) == len(confirmed))
        _require(all(point in {*slide.bullets, *slide.reveal_prompts} or point in slide.speaker_notes
                     for point in confirmed))
        _require(isinstance(group, list) and (group or confirmed) and (slide.citations or confirmed))
        by_id = {}
        for chunk in group:
            _validate_chunk(chunk)
            kind = chunk.get("kind", "primary")
            _require(kind in {"primary", "supplemental"})
            if kind == "primary":
                _validate_primary(chunk, source)
                legacy_guidance.setdefault(chunk["id"], chunk)
                if chunk["id"] in by_guidance_id:
                    _require(chunk["text"] == by_guidance_id[chunk["id"]]["text"])
            else:
                _validate_reference(chunk)
            _require(chunk["id"] not in by_id)
            by_id[chunk["id"]] = chunk
        _require(all(cite in by_id for cite in slide.citations))
        expected = [Citation(chunk_id=cite, source=by_id[cite]["source"],
                            section=by_id[cite]["section"], pages=by_id[cite]["pages"],
                            kind=by_id[cite].get("kind", "primary"),
                            url=by_id[cite].get("url") if by_id[cite].get("kind") == "supplemental" else None)
                    for cite in slide.citations]
        _require(sorted((c.model_dump_json() for c in expected)) ==
                 sorted(c.model_dump_json() for c in slide.sources))
    reviews = []
    _require(isinstance(payload["visual_reviews"], list))
    seen_pages = set()
    for item in payload["visual_reviews"]:
        _require(isinstance(item, dict))
        _require(type(item["page_number"]) is int and 1 <= item["page_number"] <= source.page_count)
        _require(item["page_number"] not in seen_pages)
        seen_pages.add(item["page_number"])
        _require(item["filename"] == source.filename and item["source_sha256"] == source.sha256)
        for key in ("image_sha256", "provider", "model"):
            _text(item[key])
        _require(item["status"] == "unreviewed")
        for key in ("missing", "uncertainties"):
            _require(isinstance(item[key], list))
            for finding in item[key]:
                _text(finding)
        reviews.append(PageReview(**{**item, "missing": tuple(item["missing"]),
                                     "uncertainties": tuple(item["uncertainties"])}))
    _validate_presentation(deck, deck_bytes)
    return ReviewInputs(spec, outline, deck, source, tuple(tuple(group) for group in chunks),
                        tuple(reviews), payload["deck_sha256"],
                        tuple(guidance) or tuple(legacy_guidance.values()),
                        tuple(map(tuple, confirmations)) if any(confirmations) else ())


def _validate_presentation(deck, deck_bytes, *, check_citations=False):
    actual = Presentation(BytesIO(deck_bytes))
    citations = [citation for model in deck.slides for citation in model.sources]
    _require(len(actual.slides) == len(deck.slides) + bool(citations))
    if citations:
        _require(actual.slides[-1].shapes.title.text == "References")
        _require(validate_reveal_timing(actual.slides[-1], []))
    # Use python-pptx's own string encoding for newlines, soft breaks and emoji.
    expected = Presentation()
    enriched = any(citation.kind == "supplemental" for citation in citations)
    for model, slide in zip(deck.slides, actual.slides, strict=False):
        reference = expected.slides.add_slide(expected.slide_layouts[1])
        reference.shapes.title.text = model.title
        _require(slide.shapes.title.text == reference.shapes.title.text)
        body = reference.placeholders[1].text_frame
        _require(bool(model.bullets))
        if model.reveal_prompts:
            _validate_reveals(slide, model, body)
        else:
            _require(validate_reveal_timing(slide, []))
            body.text = model.bullets[0]
            first_bullet = body.text
            for bullet in model.bullets[1:]:
                body.add_paragraph().text = bullet
            actual_body = slide.placeholders[1].text_frame
            continuations = [shape for shape in slide.shapes if shape.name == "Eir teaching continuation"]
            if continuations:
                _require(len(continuations) == 1 and len(model.bullets) == 2)
                continuation = continuations[0].text_frame
                _require(actual_body.text == first_bullet and continuation.text == body.paragraphs[-1].text)
                actual_text = f"{actual_body.text}\n{continuation.text}"
            else:
                actual_text = actual_body.text
            _require(actual_text == body.text)
        notes = reference.notes_slide.notes_text_frame
        notes.text = model.speaker_notes
        actual_notes = slide.notes_slide.notes_text_frame
        # Citation paragraphs are export labels, not clinician-authored notes.
        count = len(notes.paragraphs)
        _require(len(actual_notes.paragraphs) == count + 1 + len(model.sources))
        _require("\n".join(p.text for p in actual_notes.paragraphs[:count]) == notes.text)
        if check_citations:
            from src.render import _add_citation

            notes.add_paragraph().text = ""
            for citation in model.sources:
                _add_citation(notes.add_paragraph(), citation, enriched=enriched)
            _require(_text_and_links(actual_notes) == _text_and_links(notes))

    if check_citations and citations:
        from src.render import _add_references

        refs = {}
        for citation in citations:
            refs.setdefault((citation.kind, citation.source, citation.url), citation)
        _add_references(expected, refs.values(), enriched=enriched)
        _require(_text_and_links(actual.slides[-1].placeholders[1].text_frame) ==
                 _text_and_links(expected.slides[-1].placeholders[1].text_frame))


def _text_and_links(frame):
    return [(paragraph.text, [run.hyperlink.address for run in paragraph.runs if run.hyperlink.address])
            for paragraph in frame.paragraphs]


def _validate_reveals(slide, model, reference_frame):
    reveal_shapes = [shape for shape in slide.shapes if shape.name.startswith("Eir reveal ")]
    _require(len(reveal_shapes) == 2 * len(model.reveal_prompts))
    by_name = {shape.name: shape for shape in reveal_shapes}
    answer_ids = []
    for number, (prompt, bullet) in enumerate(zip(model.reveal_prompts, model.bullets, strict=True), 1):
        question = by_name[f"Eir reveal question {number}"]
        answer = by_name[f"Eir reveal answer {number}"]
        reference_frame.text = prompt
        _require(question.text_frame.text == reference_frame.text)
        reference_frame.text = bullet
        _require(answer.text_frame.text == reference_frame.text)
        answer_ids.append(answer.shape_id)
    _require(validate_reveal_timing(slide, answer_ids))


def validate_exported_presentation(deck, deck_path):
    """Check teaching text, notes, citations and native reveals before publishing."""
    try:
        _validate_presentation(deck, Path(deck_path).read_bytes(), check_citations=True)
    except _READ_ERRORS:
        raise ReviewInputsError("The PowerPoint export did not preserve the reviewed lesson.") from None


_READ_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, BadZipFile, XMLSyntaxError)


def read_review_inputs(path: Path, deck_path: Path) -> ReviewInputs:
    """Read only the two explicitly supplied local files; never follow stored links."""
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
        _require(isinstance(document, dict) and set(document) == {"payload", "payload_sha256"})
        payload = document["payload"]
        _require(document["payload_sha256"] == _digest(payload))
        return _validate(payload, Path(deck_path).read_bytes())
    except _READ_ERRORS:
        raise ReviewInputsError("Review inputs could not be validated. Export the deck and review inputs again.") from None


def write_review_inputs(path, deck_path, *, spec: RequestSpec, outline: Outline,
                        deck: Deck, source: SelectedPdf, chunks, visual_reviews=(), guidance=(),
                        instructor_confirmations=()) -> None:
    """Validate before writing a self-contained manifest without PDF bytes or paths."""
    try:
        deck_bytes = Path(deck_path).read_bytes()
        groups = [list(group) for group in chunks]
        payload = {"version": 1, "deck_sha256": sha256(deck_bytes).hexdigest(),
                   "spec": spec.model_dump(), "outline": outline.model_dump(), "deck": deck.model_dump(),
                   "source": {key: getattr(source, key) for key in
                              ("filename", "title", "sha256", "warnings", "extractor", "page_count")},
                   "chunks": groups, "chunks_sha256": _digest(groups),
                   "visual_reviews": [asdict(review) for review in visual_reviews]}
        if guidance:
            payload["guidance"] = list(guidance)
        if any(instructor_confirmations):
            payload["instructor_confirmations"] = instructor_confirmations
        payload = json.loads(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        _validate(payload, deck_bytes)
        Path(path).write_text(json.dumps({"payload": payload, "payload_sha256": _digest(payload)},
                                        ensure_ascii=False, indent=2), encoding="utf-8")
    except _READ_ERRORS:
        raise ReviewInputsError("Review inputs could not be saved. Check the deck and retained source evidence.") from None
