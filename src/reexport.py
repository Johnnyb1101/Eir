"""Reformat a saved Eir bundle with its approved text and evidence."""

import argparse
import json
import re
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from src.packet import visual_credit_section
from src.render import ImagePlacement, render_deck
from src.review_context import read_review_inputs, write_review_inputs

_IMAGE_KEYS = {"slide_number", "slide_title", "filename", "sha256", "alt_text", "credit", "source_url",
               "license_url", "changes"}
_REVEAL_CUE = "Ask each question and pause for a response. Click once to reveal each answer."


def _verified_image(path, deck):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != _IMAGE_KEYS:
        raise ValueError("The image record must include the slide, attribution, license, and image fingerprint.")
    number = data["slide_number"]
    if type(number) is not int or not 1 <= number <= len(deck.slides):
        raise ValueError("The image must be assigned to an existing teaching slide.")
    if any(not isinstance(data[key], str) or not data[key].strip() for key in _IMAGE_KEYS - {"slide_number"}):
        raise ValueError("The image record contains missing or invalid text fields.")
    if data["slide_title"] != deck.slides[number - 1].title:
        raise ValueError("The image record does not match the approved slide title.")
    for key in ("source_url", "license_url"):
        value = data[key]
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.username or any(c.isspace() or c in "<>" for c in value):
            raise ValueError("Image source and license records must have public HTTPS links.")
    image_path = path.parent / data["filename"]
    if image_path.resolve().parent != path.parent.resolve():
        raise ValueError("Keep the credited image next to its local attribution record.")
    if sha256(image_path.read_bytes()).hexdigest() != data["sha256"].casefold():
        raise ValueError("The local image does not match its verified fingerprint.")
    credit = {key: data[key] for key in ("slide_number", "credit", "source_url", "license_url", "changes", "alt_text")}
    credit["sha256"] = data["sha256"].casefold()
    placement = ImagePlacement(slide_number=number, path=image_path, alt_text=data["alt_text"],
                               credit=data["credit"], source_url=data["source_url"])
    return placement, credit


def _paragraph_signature(text_frame):
    return [(paragraph.text, tuple(run.hyperlink.address for run in paragraph.runs if run.hyperlink.address))
            for paragraph in text_frame.paragraphs]


def _verify_citations_and_notes(original_path, redesigned_path, cue_positions=None):
    original = Presentation(original_path)
    redesigned = Presentation(redesigned_path)
    old_references = _paragraph_signature(original.slides[-1].placeholders[1].text_frame)
    new_references = _paragraph_signature(redesigned.slides[-1].placeholders[1].text_frame)
    if old_references != new_references:
        raise ValueError("The redesigned references differ from the reviewed presentation.")
    for number, (old, new) in enumerate(zip(original.slides, redesigned.slides, strict=True), 1):
        old_notes = _paragraph_signature(old.notes_slide.notes_text_frame) if old.has_notes_slide else []
        new_notes = _paragraph_signature(new.notes_slide.notes_text_frame) if new.has_notes_slide else []
        if cue_positions and number in cue_positions:
            old_notes.insert(cue_positions[number], (_REVEAL_CUE, ()))
        if old_notes != new_notes:
            raise ValueError(f"Slide {number} notes or citation links changed during re-export.")


def _retain_image(original_deck, staging_path, credit):
    slide = Presentation(original_deck).slides[credit["slide_number"] - 1]
    pictures = [shape.image for shape in slide.shapes if shape.shape_type == MSO_SHAPE_TYPE.PICTURE
                and sha256(shape.image.blob).hexdigest() == credit["sha256"]]
    if len(pictures) != 1:
        raise ValueError("The saved figure no longer matches its attribution record.")
    image_path = staging_path / "retained-figure"
    image_path.write_bytes(pictures[0].blob)
    return ImagePlacement(slide_number=credit["slide_number"], path=image_path, alt_text=credit["alt_text"],
                          credit=credit["credit"], source_url=credit["source_url"])


def _with_reveal_prompts(inputs, path):
    record = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(record, dict) or not record:
        raise ValueError("The reveal record must map teaching slide numbers to question lists.")
    slides, entries = inputs.deck.slides.copy(), inputs.outline.entries.copy()
    changed = {}
    cue_positions = {}
    for key, prompts in record.items():
        if not re.fullmatch(r"[1-9][0-9]*", key) or not 1 <= int(key) <= len(slides):
            raise ValueError("Use existing one-based teaching slide numbers in the reveal record.")
        number = int(key)
        index = number - 1
        if not isinstance(prompts, list) or not prompts or len(prompts) != len(slides[index].bullets):
            raise ValueError(f"Provide one question for each answer on slide {number}.")
        slide = slides[index]
        notes = slide.speaker_notes
        if not slide.reveal_prompts:
            cue_positions[number] = len(notes.split("\n"))
            notes = f"{notes}\n{_REVEAL_CUE}"
        slides[index] = type(slide).model_validate(
            {**slide.model_dump(), "speaker_notes": notes, "reveal_prompts": prompts}, strict=True,
        )
        entries[index] = type(entries[index]).model_validate(
            {**entries[index].model_dump(), "reveal_prompts": prompts}, strict=True,
        )
        changed[number] = slides[index].reveal_prompts
    return replace(inputs, deck=inputs.deck.model_copy(update={"slides": slides}),
                   outline=inputs.outline.model_copy(update={"entries": entries})), changed, cue_positions


def reexport_reviewed_deck(output_root, bundle_id, new_id, *, layouts=None, image_record=None, reveal_record=None):
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in (bundle_id, new_id)):
        raise ValueError("Use saved run IDs for the source and destination.")
    root = Path(output_root).resolve()
    runs = root / "runs"
    manifests = root / ".review-inputs"
    source = runs / bundle_id
    destination = runs / new_id
    original_manifest = manifests / f"{bundle_id}.json"
    final_manifest = manifests / f"{new_id}.json"
    if any(path.resolve() != path for path in (runs, manifests, source, original_manifest)):
        raise ValueError("The saved bundle must be inside Eir's local output folder.")
    if any(path.exists() or path.is_symlink() for path in (destination, final_manifest)):
        raise FileExistsError("The destination run already exists. Choose another run ID.")

    original_deck = source / "deck.pptx"
    original_packet = source / "review_packet.md"
    original_log = source / "run.json"
    if any(path.resolve() != path for path in (original_deck, original_packet, original_log)):
        raise ValueError("Use the files in the saved bundle.")
    inputs = read_review_inputs(original_manifest, original_deck)
    packet = original_packet.read_text(encoding="utf-8")
    audit = json.loads(original_log.read_text(encoding="utf-8"))
    if not isinstance(audit, list) or not audit or any(not isinstance(event, dict) for event in audit):
        raise ValueError("The saved audit log is invalid.")
    previous_design = next((event for event in reversed(audit)
                            if event.get("action") == "powerpoint_design_reexport"
                            and event.get("deck_sha256") == inputs.deck_sha256), {})
    selected_layouts = {int(number): layout for number, layout in previous_design.get("layouts", {}).items()}
    selected_layouts.update(layouts or {})
    previous_credit = previous_design.get("image")
    prompts_added = {}
    cue_positions = {}
    if reveal_record is not None:
        inputs, prompts_added, cue_positions = _with_reveal_prompts(inputs, reveal_record)
        for number in prompts_added:
            if selected_layouts.get(number) == "comparison" and number not in (layouts or {}):
                selected_layouts.pop(number)
    image, credit = _verified_image(Path(image_record), inputs.deck) if image_record else (None, None)

    with TemporaryDirectory(dir=runs) as staging:
        staging_path = Path(staging)
        staged_bundle = staging_path / "bundle"
        staged_bundle.mkdir()
        deck_path = staged_bundle / original_deck.name
        if previous_credit is not None:
            previous_section = visual_credit_section(previous_credit)
            if previous_section not in packet:
                raise ValueError("The saved image credit is missing from the review packet.")
            packet = packet.replace(previous_section, "", 1)
            if image is None:
                image, credit = _retain_image(original_deck, staging_path, previous_credit), previous_credit
        render_deck(inputs.deck, deck_path, layouts=selected_layouts, image=image)
        _verify_citations_and_notes(original_deck, deck_path, cue_positions)
        manifest = staging_path / "review-inputs.json"
        write_review_inputs(manifest, deck_path, spec=inputs.spec, outline=inputs.outline, deck=inputs.deck,
                            source=inputs.source, chunks=inputs.chunks, visual_reviews=inputs.visual_reviews,
                            guidance=inputs.guidance)
        packet += (f"\n## Design re-export\n\nThis export uses the approved teaching content and recorded verdicts "
                   f"from `{bundle_id}`. The export applied presentation formatting.\n")
        if prompts_added:
            packet += "\n## Question-first delivery\n\nInstructor-supplied prompts accompany the reviewed answers.\n"
            for number, prompts in sorted(prompts_added.items()):
                packet += f"\n### Slide {number}\n\n"
                packet += "".join(f"- {prompt}\n" for prompt in prompts)
                if number in cue_positions:
                    packet += f"\n**Instructor cue** — {_REVEAL_CUE}\n"
        if credit is not None:
            packet += "The credited teaching figure was checked against its publication separately from the slide verdicts.\n"
            packet += "\n" + visual_credit_section(credit)
        (staged_bundle / original_packet.name).write_text(packet, encoding="utf-8")
        audit.append({"agent": "eir", "action": "powerpoint_design_reexport", "source_bundle": bundle_id,
                      "previous_deck_sha256": inputs.deck_sha256,
                      "deck_sha256": sha256(deck_path.read_bytes()).hexdigest(),
                      "layouts": selected_layouts, "image": credit, "reveal_prompts_added": prompts_added,
                      "time": datetime.now().astimezone().isoformat(timespec="seconds")})
        (staged_bundle / original_log.name).write_text(json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8")
        manifest_bytes = manifest.read_bytes()
        claimed = False
        try:
            with final_manifest.open("xb") as saved:
                claimed = True
                saved.write(manifest_bytes)
            staged_bundle.rename(destination)
        except OSError:
            if claimed:
                final_manifest.unlink()
            raise
    return destination


def _parse_layout(value):
    number, _, layout = value.partition(":")
    if not number.isascii() or not number.isdecimal() or int(number) < 1 or layout not in {"comparison", "readback"}:
        raise argparse.ArgumentTypeError("Use a teaching slide number and layout, such as 6:comparison.")
    return int(number), layout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle_id", help="ID of an existing Eir run with saved review inputs")
    parser.add_argument("new_id", help="New saved run ID for the redesigned deck")
    parser.add_argument("--output-root", type=Path, default=Path("output"))
    parser.add_argument("--layout", type=_parse_layout, action="append", default=[])
    parser.add_argument("--image-record", type=Path, help="Local JSON record for a verified image and its license")
    parser.add_argument("--reveal-record", type=Path, help="Local JSON mapping slide numbers to question lists")
    args = parser.parse_args()
    if len(dict(args.layout)) != len(args.layout):
        parser.error("Assign only one layout per slide.")
    try:
        print(reexport_reviewed_deck(args.output_root, args.bundle_id, args.new_id,
                                     layouts=dict(args.layout), image_record=args.image_record,
                                     reveal_record=args.reveal_record))
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
