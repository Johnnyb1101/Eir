def visual_credit_line(image):
    if image.get("reuse_confirmed"):
        return f"- Slide {image['slide_number']}. {image['credit']}. {image['changes']}\n"
    if not image.get("license_url"):
        return (f"- Slide {image['slide_number']}. {image['credit']} "
                f"[Teaching source](<{image['source_url']}>). {image['changes']}\n")
    return (f"- Slide {image['slide_number']}. {image['credit']} "
            f"[Original publication](<{image['source_url']}>). "
            f"[License](<{image['license_url']}>). {image['changes']}\n")


def visual_credit_section(image):
    return "\n## Image credit\n\n" + visual_credit_line(image)


def automatic_visual_summary(events, credits):
    search = next((event for event in reversed(events) if event.get("action") == "automatic_visuals_checked"), None)
    if search is None:
        return None
    retained = sum(credit.get("automatic") is True for credit in credits)
    notes = tuple(search["notes"])
    if retained < search["added"]:
        notes += ("A slide revision removed an automatically selected figure from this deck.",)
    return {"added": retained, "notes": notes}


def write_packet(deck, verdicts, attempts, path, *, selected_source=None, visual_reviews=(),
                 full_deck_review=False, lesson_review=None, image_credits=(), instructor_confirmations=(),
                 visual_search=None):
    if len(deck.slides) != len(verdicts):
        raise ValueError(f"{len(deck.slides)} slides but {len(verdicts)} verdicts")
    if len(deck.slides) != len(attempts):
        raise ValueError(f"{len(deck.slides)} slides but {len(attempts)} attempt counts")
    enriched = any(c.kind == "supplemental" for slide in deck.slides for c in slide.sources)
    lines = []
    lines.append(f"# Review Packet: {deck.title}")
    lines.append("")
    if selected_source is not None:
        label = "Selected source PowerPoint" if selected_source.extractor == "pptx" else "Selected source PDF"
        lines.extend([f"## {label}", selected_source.filename,
                      f"Text extractor `{selected_source.extractor}`",
                      f"SHA-256 fingerprint `{selected_source.sha256}`", ""])
        for warning in selected_source.warnings:
            lines.append(f"- {warning}")
        if selected_source.warnings:
            lines.append("")
    if visual_reviews:
        lines.extend(["## Unreviewed visual checks", "Verify these findings against the original PDF pages.", ""])
        for review in visual_reviews:
            if selected_source is None or review.source_sha256 != selected_source.sha256:
                raise ValueError("Visual check must match the selected PDF fingerprint")
            lines.extend([f"### PDF page {review.page_number}", f"{review.provider} / {review.model}"])
            for item in review.missing or ("The agent reported no missing material.",):
                lines.append(f"- {item}")
            for item in review.uncertainties:
                lines.append(f"- Uncertainty · {item}")
            lines.append("")
    if full_deck_review:
        lines.extend(["## Full-deck re-review", "Each teaching slide received a fresh verdict on the saved PowerPoint.", ""])
    if lesson_review is not None:
        lines.extend(["## Whole-lesson review", f"**Status:** {lesson_review.status.upper()}"])
        if lesson_review.error:
            lines.append(f"**Review error:** {lesson_review.error}")
        for issue in lesson_review.issues:
            location = f"Slide {issue.slide_number}" if issue.slide_number is not None else "Whole lesson"
            lines.append(f"- {location} · {issue.category}: {issue.message}")
        lines.append("")
    for i, (slide, verdict) in enumerate(zip(deck.slides, verdicts)):
        slide_number = i + 1
        lines.append(f"## Slide {slide_number}: {slide.title}")
        if slide.reveal_prompts:
            lines.extend(["**Questions and click-to-reveal answers**", ""])
            for number, (prompt, answer) in enumerate(zip(slide.reveal_prompts, slide.bullets, strict=True), start=1):
                lines.extend([f"{number}. {prompt}", f"   - **Answer:** {answer}"])
        else:
            lines.append("**Content:**")
            for bullet in slide.bullets:
                lines.append(f"- {bullet}")
        lines.append("")
        lines.append("**Speaker notes:**")
        lines.append(slide.speaker_notes)
        lines.append("")
        if instructor_confirmations and instructor_confirmations[i]:
            lines.extend(["**Instructor confirmed:**", *[f"- {point}" for point in instructor_confirmations[i]], ""])
        lines.append("**Citations:**")
        for c in slide.sources:
            location = f"{c.source}, {c.section}"
            if c.pages and not c.has_slide_locator:
                location += f", {c.pages}"
            if not enriched:
                citation = f"- {location}"
                if c.url:
                    citation += f" ([source link]({c.url}))"
                lines.append(citation)
                continue
            label = "Supplemental source" if c.kind == "supplemental" else (
                "Primary source" if c.has_slide_locator else "Primary CPG"
            )
            if c.url:
                location += f" ([source link]({c.url}))"
            lines.append(f"- {label}: {location}")
        if verdict.passed:
            lines.append(f"**Verdict:** PASS (attempts: {attempts[i]})")
        else:
            lines.append(f"**Verdict:** NEEDS REVIEW (attempts: {attempts[i]})")
            for p in verdict.problems:
                lines.append(f"- {p}")
        lines.append("")
    text = "\n".join(lines)
    if image_credits:
        text += "\n\n## Image credit\n\n" + "".join(map(visual_credit_line, image_credits))
    if visual_search is not None:
        notes = visual_search["notes"]
        text += "\n\n## Automatic visual search\n\n"
        if not notes and visual_search["added"] == 0:
            text += "No slides were selected for automatic visuals.\n"
        text += "".join(f"- {note}\n" for note in notes)
        if not notes and visual_search["added"]:
            text += "See image credits for the automatically included figures.\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
