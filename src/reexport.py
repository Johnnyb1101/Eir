"""Reformat a saved Eir bundle with its approved text and evidence."""

import argparse
import json
import re
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.opc.constants import RELATIONSHIP_TYPE as RT

from src.packet import visual_credit_line
from src.render import ImagePlacement, render_deck
from src.review_context import read_review_inputs, write_review_inputs

_IMAGE_KEYS = {"slide_number", "slide_title", "filename", "sha256", "alt_text", "credit", "source_url",
               "license_url", "changes"}
_REVEAL_CUE = "Ask each question and pause for a response. Click once to reveal each answer."


def _figure_key(data):
    if "key" not in data:
        if "visible_numbers" in data:
            raise ValueError("A figure with declared visible numbers requires a complete numbered key.")
        return ()
    key = data["key"]
    if not isinstance(key, dict) or not key or any(
        not isinstance(number, str) or not re.fullmatch(r"[1-9][0-9]*", number)
        or not isinstance(label, str) or not label.strip() or len(label.splitlines()) != 1
        for number, label in key.items()
    ):
        raise ValueError("A figure key must map each printed positive number to a visible, single-line label.")
    if "visible_numbers" in data:
        numbers = data["visible_numbers"]
        if (not isinstance(numbers, list) or any(type(n) is not int or n < 1 for n in numbers)
                or len(numbers) != len(set(numbers)) or {str(n) for n in numbers} != set(key)):
            raise ValueError("The numbered key must match every declared visible number exactly once.")
    return tuple(sorted(key.items(), key=lambda item: int(item[0])))


def _verified_image(path, deck, data):
    if not isinstance(data, dict) or set(data) - {"key", "visible_numbers"} != _IMAGE_KEYS:
        raise ValueError("The image record must include the slide, attribution, license, and image fingerprint.")
    number = data["slide_number"]
    slides = deck.slides if hasattr(deck, "slides") else deck.entries
    if type(number) is not int or not 1 <= number <= len(slides):
        raise ValueError("The image must be assigned to an existing teaching slide.")
    if any(not isinstance(data[key], str) or not data[key].strip() for key in _IMAGE_KEYS - {"slide_number"}):
        raise ValueError("The image record contains missing or invalid text fields.")
    if data["slide_title"] != slides[number - 1].title:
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
    credit["slide_title"] = data["slide_title"]
    key = _figure_key(data)
    if key:
        credit["key"] = dict(key)
    if "visible_numbers" in data:
        credit["visible_numbers"] = list(data["visible_numbers"])
    placement = ImagePlacement(slide_number=number, path=image_path, alt_text=data["alt_text"],
                               credit=data["credit"], source_url=data["source_url"], key=key)
    return placement, credit


def load_image_records(path, deck):
    """Load a local verified figure record or a list of records beside their media."""
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    records = data if isinstance(data, list) else [data]
    if not records:
        raise ValueError("Supply at least one image record.")
    placements, credits = [], []
    for record in records:
        placement, credit = _verified_image(path, deck, record)
        if credit in credits:
            raise ValueError("The same figure record appears more than once.")
        placements.append(placement)
        credits.append(credit)
    return placements, credits


def _paragraph_signature(text_frame):
    return [(paragraph.text, tuple(run.hyperlink.address for run in paragraph.runs if run.hyperlink.address))
            for paragraph in text_frame.paragraphs]


def _verify_citations_and_notes(original_path, redesigned_path, cue_positions=None, *, has_references=True):
    original = Presentation(original_path)
    redesigned = Presentation(redesigned_path)
    if has_references:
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


def _retain_image(presentation, staging_path, credit):
    slide = presentation.slides[credit["slide_number"] - 1]
    pictures = [shape.image for shape in slide.shapes if shape.shape_type == MSO_SHAPE_TYPE.PICTURE
                and sha256(shape.image.blob).hexdigest() == credit["sha256"]
                and shape._element.nvPicPr.cNvPr.get("descr") == credit["alt_text"]]
    if len(pictures) != 1:
        raise ValueError("The saved figure no longer matches its attribution record.")
    image_path = staging_path / f"retained-{credit['sha256']}"
    image_path.write_bytes(pictures[0].blob)
    return ImagePlacement(slide_number=credit["slide_number"], path=image_path, alt_text=credit["alt_text"],
                          credit=credit["credit"], source_url=credit.get("source_url"), key=_figure_key(credit),
                          automatic=credit.get("automatic") is True)


def validate_exported_figures(path, credits):
    """Compare the saved visible numbered keys and embedded figures to their approved records."""
    presentation = Presentation(path)
    teaching_count = len(presentation.slides)
    if teaching_count:
        last_title = presentation.slides[-1].shapes.title
        if last_title is not None and last_title.text == "References":
            teaching_count -= 1
    by_slide = defaultdict(list)
    for credit in credits:
        number = credit.get("slide_number")
        if type(number) is not int or not 1 <= number <= teaching_count:
            raise ValueError("A saved figure credit points outside the teaching slides.")
        by_slide[number].append(credit)
    for number, slide in enumerate(presentation.slides, 1):
        pictures = [shape for shape in slide.shapes if shape.shape_type == MSO_SHAPE_TYPE.PICTURE]
        captions = [shape for shape in slide.shapes if shape.has_text_frame]
        records = by_slide[number]
        if len(pictures) != len(records):
            raise ValueError(f"Slide {number} has a different number of pictures and attribution records.")
        for index, record in enumerate(records, 1):
            if "slide_title" in record and slide.shapes.title.text != record["slide_title"]:
                raise ValueError(f"Slide {number} does not match the approved figure's slide title.")
            local = record.get("reuse_confirmed") is True
            if local and (not re.fullmatch(r"[a-f0-9]{64}", record.get("source_sha256", ""))
                          or record.get("source_url")):
                raise ValueError(f"Slide {number} is missing local figure provenance.")
            matches = [shape for shape in pictures if sha256(shape.image.blob).hexdigest() == record["sha256"]
                       and shape._element.nvPicPr.cNvPr.get("descr") == record["alt_text"]]
            if len(matches) != 1:
                raise ValueError(f"Slide {number} figure does not match its fingerprint and alternative text.")
            picture = matches[0]
            pictures.remove(picture)
            approved_text = {record["credit"]}
            if "slide_title" not in record:
                # Legacy adaptation captions omit the publication locator beside an image.
                adaptation = re.fullmatch(r"([^,]+), .+, adapted from ([^·]+) · (CC [^·]+)", record["credit"])
                if adaptation:
                    publisher, creator, license_name = adaptation.groups()
                    approved_text.add(f"{publisher} / {creator} · {license_name}")
            caption = next((shape for shape in captions if shape.text in approved_text
                            and any(run.hyperlink.address == record.get("source_url") and run.text.strip()
                                    for p in shape.text_frame.paragraphs for run in p.runs)
                            and (local or record.get("source_url"))), None)
            if caption is None:
                raise ValueError(f"Slide {number} is missing its visible linked figure attribution.")
            captions.remove(caption)
            shapes = [picture, caption]
            key = _figure_key(record)
            if key:
                keys = [s for s in slide.shapes if s.name == f"Eir figure key {index}" and s.has_text_frame]
                if len(keys) != 1 or keys[0].text != "\n".join(f"{n}. {label}" for n, label in key):
                    raise ValueError(f"Slide {number} is missing the complete visible numbered figure key.")
                shapes.extend(keys)
            for shape in shapes:
                if (min(shape.left, shape.top) < 0 or min(shape.width, shape.height) <= 0
                        or shape.left + shape.width > presentation.slide_width
                        or shape.top + shape.height > presentation.slide_height):
                    raise ValueError(f"Slide {number} contains an off-slide figure or numbered key.")


def _preserve_authored_slides(source, target_path, numbers):
    """Carry legacy artwork and its layout together, remapping local package relationships."""
    target = Presentation(target_path)
    for number in numbers:
        old, new = source.slides[number - 1], target.slides[number - 1]
        content = deepcopy(old._element)
        for element in content.iter():
            for attribute, rid in list(element.attrib.items()):
                if not attribute.startswith("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"):
                    continue
                rel = old.part.rels[rid]
                if rel.reltype == RT.IMAGE and not rel.is_external:
                    _, new_id = new.part.get_or_add_image_part(BytesIO(rel.target_part.blob))
                elif rel.reltype == RT.HYPERLINK and rel.is_external:
                    new_id = new.part.relate_to(rel.target_ref, RT.HYPERLINK, is_external=True)
                else:
                    raise ValueError(f"Slide {number} contains an unsupported artwork relationship.")
                element.set(attribute, new_id)
        new._element[:] = list(content)
    target.save(target_path)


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


def _figure_design(log, deck_sha256):
    return next((event for event in reversed(log)
                 if event.get("action") == "powerpoint_design_reexport"
                 and event.get("deck_sha256") == deck_sha256), {})


def figure_credits(log, deck_sha256):
    """Return credits from the most recent design record for these exact PowerPoint bytes."""
    design = _figure_design(log, deck_sha256)
    first = [design["image"]] if design.get("image") else []
    additional = design.get("additional_images", ())
    if not isinstance(additional, (tuple, list)) or not all(isinstance(x, dict) for x in [*first, *additional]):
        raise ValueError("The saved figure attribution records are invalid.")
    return [*first, *additional]


def restore_standard_figures(deck_path, log, staging_path):
    """Recover verified figure placements for a repair that uses the standard slide layouts."""
    digest = sha256(Path(deck_path).read_bytes()).hexdigest()
    design = _figure_design(log, digest)
    credits = figure_credits(log, digest)
    if (design.get("layouts") or design.get("preserved_visual_slides")
            or (design.get("additional_images") and not design.get("figure_layout_version"))):
        raise ValueError("This deck has custom layouts or manually positioned artwork. "
                         "Use the original reviewed deck and re-export its design.")
    validate_exported_figures(deck_path, credits)
    presentation = Presentation(deck_path)
    return tuple((_retain_image(presentation, Path(staging_path), credit), credit) for credit in credits)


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
    previous_design = _figure_design(audit, inputs.deck_sha256)
    selected_layouts = {int(number): layout for number, layout in previous_design.get("layouts", {}).items()}
    selected_layouts.update(layouts or {})
    previous_credits = figure_credits(audit, inputs.deck_sha256)
    authored = set(previous_design.get("preserved_visual_slides", []))
    if previous_design.get("additional_images") and not previous_design.get("figure_layout_version"):
        authored.update(record["slide_number"] for record in previous_credits)
    prompts_added = {}
    cue_positions = {}
    if reveal_record is not None:
        inputs, prompts_added, cue_positions = _with_reveal_prompts(inputs, reveal_record)
        for number in prompts_added:
            if selected_layouts.get(number) == "comparison" and number not in (layouts or {}):
                selected_layouts.pop(number)
    images, credits = load_image_records(image_record, inputs.deck) if image_record else ([], [])
    additions = [(image, credit) for image, credit in zip(images, credits, strict=True)
                 if credit not in previous_credits]
    images = [image for image, _ in additions]
    credits = [credit for _, credit in additions]
    changed = {n for n, value in (layouts or {}).items() if previous_design.get("layouts", {}).get(str(n)) != value}
    changed.update(prompts_added)
    changed.update(credit["slide_number"] for credit in credits)
    if authored & changed:
        numbers = ", ".join(map(str, sorted(authored & changed)))
        raise ValueError(f"Slides {numbers} contain manually positioned artwork. Keep those slides' "
                         "layout, figures, and reveal sequence together during re-export.")
    validate_exported_figures(original_deck, previous_credits)

    with TemporaryDirectory(dir=runs) as staging:
        staging_path = Path(staging)
        staged_bundle = staging_path / "bundle"
        staged_bundle.mkdir()
        deck_path = staged_bundle / original_deck.name
        original = Presentation(original_deck)
        retained_images = []
        for previous_credit in previous_credits:
            previous_line = visual_credit_line(previous_credit).rstrip("\n")
            if previous_line not in packet.splitlines():
                raise ValueError("The saved image credit is missing from the review packet.")
            if previous_credit["slide_number"] not in authored:
                retained_images.append(_retain_image(original, staging_path, previous_credit))
        combined_credits = previous_credits + credits
        render_deck(inputs.deck, deck_path, layouts=selected_layouts, images=retained_images + images)
        if authored:
            _preserve_authored_slides(original, deck_path, authored | {len(original.slides)})
        validate_exported_figures(deck_path, combined_credits)
        _verify_citations_and_notes(original_deck, deck_path, cue_positions,
                                    has_references=any(slide.sources for slide in inputs.deck.slides))
        manifest = staging_path / "review-inputs.json"
        write_review_inputs(manifest, deck_path, spec=inputs.spec, outline=inputs.outline, deck=inputs.deck,
                            source=inputs.source, chunks=inputs.chunks, visual_reviews=inputs.visual_reviews,
                            guidance=inputs.guidance, instructor_confirmations=inputs.instructor_confirmations)
        packet += (f"\n## Design re-export\n\nThis export uses the approved teaching content and recorded verdicts "
                   f"from `{bundle_id}`. The export applied presentation formatting.\n")
        if prompts_added:
            packet += "\n## Question-first delivery\n\nInstructor-supplied prompts accompany the reviewed answers.\n"
            for number, prompts in sorted(prompts_added.items()):
                packet += f"\n### Slide {number}\n\n"
                packet += "".join(f"- {prompt}\n" for prompt in prompts)
                if number in cue_positions:
                    packet += f"\n**Instructor cue** — {_REVEAL_CUE}\n"
        if credits:
            packet += "\n## Image credit\n\n" + "".join(visual_credit_line(credit) for credit in credits)
        (staged_bundle / original_packet.name).write_text(packet, encoding="utf-8")
        audit.append({"agent": "eir", "action": "powerpoint_design_reexport", "source_bundle": bundle_id,
                      "previous_deck_sha256": inputs.deck_sha256,
                      "deck_sha256": sha256(deck_path.read_bytes()).hexdigest(),
                      "layouts": selected_layouts, "image": combined_credits[0] if combined_credits else None,
                      "additional_images": combined_credits[1:], "figure_layout_version": 1,
                      "preserved_visual_slides": sorted(authored), "reveal_prompts_added": prompts_added,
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
    parser.add_argument("--image-record", type=Path, help="Local JSON record or array of verified figures and licenses")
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
