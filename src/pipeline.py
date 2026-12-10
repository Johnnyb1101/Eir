from dataclasses import dataclass, replace
from datetime import datetime
import json
from pathlib import Path

from pydantic import ValidationError

from src.agents.deck_review import LessonReview
from src.contracts import Deck, Outline, SlideGrade, SlideNote


@dataclass(frozen=True)
class EvidenceSource:
    id: str
    source: str
    section: str
    pages: str
    url: str | None = None
    excerpt: str | None = None
    primary: bool = True


@dataclass(frozen=True)
class TeachingPointEvidence:
    point: str
    passages: tuple[EvidenceSource, ...] = ()
    gap: str = ""
    requires_primary: bool = False
    confirmed: bool = False

    @property
    def blocked(self):
        return bool(self.gap) and not self.confirmed


@dataclass(frozen=True)
class OutlineEvidence:
    state: str
    retrieved: tuple[EvidenceSource, ...]
    fabricated: tuple[str, ...]
    unmatched: tuple[str, ...]
    supplemental: tuple[EvidenceSource, ...] = ()
    supplemental_leads: tuple[str, ...] = ()
    teaching_points: tuple[TeachingPointEvidence, ...] = ()
    primary_gap: bool = False

    @property
    def blocked(self):
        return self.primary_gap or any(point.blocked for point in self.teaching_points)


@dataclass(frozen=True)
class PreparedOutline:
    outline: Outline
    evidence: tuple[OutlineEvidence, ...]
    chunks: tuple[list[dict], ...]
    pinned_source: bool = False
    evidence_checked: bool = False
    audience: str = ""
    guidance: tuple[dict, ...] = ()
    confirmations: tuple[tuple[str, ...], ...] = ()

    def confirmed_points(self, index):
        return self.confirmations[index] if self.confirmations else ()


@dataclass(frozen=True)
class DeckDraft:
    deck: Deck
    grades: list[SlideGrade]
    attempts: list[int]
    flags: tuple[SlideNote, ...]
    lesson_review: LessonReview | None = None


@dataclass(frozen=True)
class RunArtifacts:
    deck: Path
    packet: Path
    log: Path


def _selected_guidance(selected_source):
    return tuple(dict(selected_source.as_evidence(page), kind="primary") for page in selected_source.pages if page.text)


def prepare_outline(spec, feedback=None, *, selected_source=None, supplemental=()):
    from src.agents.outliner import GroundedOutline, outline_deck

    if selected_source is not None:
        shown = [{**item, "kind": "primary", "full_text": page.text}
                 for item, page in zip(selected_source.outline_evidence(),
                                       (page for page in selected_source.pages if page.text), strict=True)]
        outline = outline_deck(spec, [*shown, *supplemental], feedback)
        available = _selected_guidance(selected_source)
        if not isinstance(outline, GroundedOutline):
            prepared = _prepare_evidence(outline, shown, selected_source.evidence_for, pinned_source=True,
                                         audience=spec.audience)
            return replace(prepared, guidance=available)
        prepared = _prepare_evidence(Outline(topic=outline.topic, entries=outline.entries), shown,
                                     selected_source.evidence_for, pinned_source=True, audience=spec.audience)
        prepared = replace(prepared, evidence_checked=True, guidance=available)
        for index, assessment in enumerate(outline.coverage):
            prepared = _apply_entry_checks(prepared, index, [*available, *supplemental], assessment)
        return prepared

    from src.retrieve import document_sections, entry_query, retrieve

    shown = document_sections(retrieve(spec.topic))
    outline = outline_deck(spec, shown, feedback)
    return _prepare_evidence(outline, shown, lambda entry: retrieve(entry_query(entry)), audience=spec.audience)


def prepare_approved_outline(outline, *, selected_source=None, indexed_source=None, audience=""):
    if (selected_source is None) == (indexed_source is None):
        raise ValueError("Provide exactly one source for the approved outline")
    if selected_source is not None:
        prepared = _prepare_evidence(outline, selected_source.outline_evidence(),
                                     selected_source.evidence_for, pinned_source=True, audience=audience)
        return replace(prepared, guidance=_selected_guidance(selected_source))

    from src.retrieve import document_sections, entry_query, retrieve

    hits = retrieve(outline.topic, source=indexed_source)
    shown = document_sections(hits)
    return _prepare_evidence(outline, shown,
                             lambda entry: retrieve(entry_query(entry), source=indexed_source),
                             pinned_source=True, audience=audience)


def _prepare_evidence(outline, shown, evidence_for, *, pinned_source=False, audience=""):
    from src.agents.outliner import classify_entry

    entry_chunks = tuple(evidence_for(entry) for entry in outline.entries)
    evidence = []
    for entry, chunks in zip(outline.entries, entry_chunks, strict=True):
        classification = classify_entry(entry, shown, chunks)
        sources = tuple(EvidenceSource(chunk["id"], chunk["source"], chunk["section"],
                                       chunk["pages"]) for chunk in chunks)
        evidence.append(OutlineEvidence(
            classification["state"], sources, tuple(classification["fabricated"]),
            tuple(classification["unmatched"]),
        ))
    return PreparedOutline(outline, tuple(evidence), entry_chunks, pinned_source=pinned_source, audience=audience)


def _source_passage(chunk, quote=None):
    return EvidenceSource(chunk["id"], chunk["source"], chunk["section"], chunk["pages"],
                          url=chunk.get("url"), excerpt=quote, primary=chunk.get("kind") != "supplemental")


def entry_points(entry):
    return (*entry.required_points, entry.objective, *entry.reveal_prompts)


def confirm_teaching_point(prepared, index, point_index):
    slide = prepared.evidence[index]
    points = list(slide.teaching_points)
    points[point_index] = replace(points[point_index], confirmed=True)
    evidence = list(prepared.evidence)
    evidence[index] = replace(slide, teaching_points=tuple(points),
                              primary_gap=any(p.blocked and p.requires_primary for p in points))
    confirmations = [prepared.confirmed_points(i) for i in range(len(evidence))]
    confirmations[index] = tuple(dict.fromkeys((*confirmations[index], points[point_index].point)))
    return replace(prepared, evidence=tuple(evidence), confirmations=tuple(confirmations))


def _apply_entry_checks(prepared, index, available, assessment):
    entry = prepared.outline.entries[index]
    by_id = {chunk["id"]: chunk for chunk in available}
    checks = {}
    for row in assessment.checks:
        checks.setdefault(row.point_number, []).append(row)
    points = []
    confirmed = set(prepared.confirmed_points(index))
    for number, point in enumerate(entry_points(entry), 1):
        rows = checks.get(number, [])
        if len(rows) != 1:
            points.append(TeachingPointEvidence(point, gap="The outline review omitted or repeated this check.",
                                                confirmed=point in confirmed))
            continue
        row, = rows
        passages = []
        for passage in row.passages:
            chunk = by_id.get(passage.chunk_id)
            quote = " ".join(passage.quote.split())
            if chunk and len(quote.split()) >= 2 and quote in " ".join(chunk["text"].split()):
                passages.append(_source_passage(chunk, quote))
        gap = row.gap.strip()
        if not passages or len(passages) != len(row.passages):
            gap = gap or "The outline review did not supply a verifiable passage for this point."
        needs_primary = row.source_requirement == "cpg_guidance" and not any(p.primary for p in passages)
        if needs_primary:
            gap = gap or "This recommendation needs an applicable passage from the selected CPG."
        points.append(TeachingPointEvidence(point, tuple(passages) if not gap else (), gap, needs_primary,
                                            point in confirmed))

    verified = {passage.id: passage for point in points for passage in point.passages}
    groups = list(prepared.chunks)
    groups[index] = sorted((by_id[key] for key in verified), key=lambda chunk: chunk.get("kind") == "supplemental")
    evidence = list(prepared.evidence)
    requested = entry.chunk_ids
    outside = entry.outside_sources
    primary_passages = tuple(passage for passage in verified.values() if passage.primary)
    state = "PARTLY SOURCED" if verified and outside else "SOURCED" if verified else "UNSOURCED"
    evidence[index] = replace(evidence[index], teaching_points=tuple(points), state=state,
                              primary_gap=any(point.blocked and point.requires_primary for point in points),
                              fabricated=tuple(key for key in requested if key not in by_id),
                              unmatched=tuple(key for key in requested if key in by_id and key not in verified),
                              retrieved=primary_passages,
                              supplemental=tuple(passage for passage in verified.values() if not passage.primary))
    return replace(prepared, chunks=tuple(groups), evidence=tuple(evidence))


def recheck_entry(prepared, index, added, *, focus=None):
    from src.agents.outliner import check_entry

    group = {chunk["id"]: chunk for chunk in (*prepared.chunks[index], *added, *prepared.guidance)}
    available = list(group.values())
    assessment = check_entry(prepared.outline.entries[index], available, **({"focus": focus} if focus else {}))
    return _apply_entry_checks(prepared, index, available, assessment)


def attach_supplemental(prepared, slide_index, result, *, primary_candidates=()):
    if prepared.evidence_checked and result.chunks:
        checked = recheck_entry(prepared, slide_index, (*primary_candidates, *result.chunks))
        evidence = list(checked.evidence)
        evidence[slide_index] = replace(evidence[slide_index], supplemental_leads=result.leads)
        return replace(checked, evidence=tuple(evidence))
    evidence = list(prepared.evidence)
    chunks = list(prepared.chunks)
    selected = evidence[slide_index]
    if result.chunks:
        # Each successful lookup replaces the previous supplement for this slide.
        primary = [chunk for chunk in chunks[slide_index] if chunk.get("kind") != "supplemental"]
        chunks[slide_index] = [*primary, *result.chunks]
        selected = replace(selected, supplemental=tuple(
            EvidenceSource(chunk["id"], chunk["source"], chunk["section"], chunk["pages"],
                           url=chunk.get("url"), excerpt=chunk["text"], primary=False)
            for chunk in result.chunks
        ))
    evidence[slide_index] = replace(selected, supplemental_leads=result.leads)
    return replace(prepared, evidence=tuple(evidence), chunks=tuple(chunks))


def _reveal_answer_problem(entry, bullets):
    if entry.reveal_prompts and (len(bullets) != len(entry.reveal_prompts) or any(not bullet.strip() for bullet in bullets)):
        return f"Write exactly {len(entry.reveal_prompts)} nonblank answer bullets in the approved question order."
    return None


def build_deck(prepared, *, on_retry=None, on_slide=None, refresh_sources=False):
    from src.agents.critic import critique_slide
    from src.agents.writer import add_sources, write_slide
    from src.llm import record_usage

    if prepared.evidence_checked and any(evidence.blocked for evidence in prepared.evidence):
        raise ValueError("Resolve the outline evidence gaps before writing slides.")

    if refresh_sources:
        if prepared.pinned_source:
            raise ValueError("Cannot refresh evidence for a pinned source")
        from src.retrieve import entry_query, retrieve

    slides = []
    grades = []
    attempts = []
    flags = []
    for index, (entry, chunks) in enumerate(zip(prepared.outline.entries, prepared.chunks, strict=True)):
        confirmed = prepared.confirmed_points(index)
        confirmation_arg = {"confirmed_points": confirmed} if confirmed else {}
        if refresh_sources:
            chunks = retrieve(entry_query(entry))
        feedback = None
        slide = None
        grade = None
        for attempt in range(1, 4):
            try:
                candidate = write_slide(entry, chunks, feedback, slide_index=index, attempt=attempt,
                                        audience=prepared.audience, **confirmation_arg)
            except (ValidationError, json.JSONDecodeError) as error:
                feedback = [f"Your previous reply was rejected: {error}"]
                if on_retry:
                    on_retry(attempt, None)
                continue
            problem = _reveal_answer_problem(entry, candidate.bullets)
            if (candidate.title != entry.title or candidate.time_minutes != entry.time_minutes
                or not candidate.bullets or any(not bullet.strip() for bullet in candidate.bullets)
                or not candidate.speaker_notes.strip()
            ):
                problem = problem or "Use the approved title and timing and provide teaching bullets and speaker notes."
            if problem:
                feedback = [problem]
                record_usage({"agent": "writer_validation", "slide_index": index, "attempt": attempt,
                              "passed": False, "problems": feedback, "time": datetime.now().isoformat(timespec="seconds")})
                if on_retry:
                    on_retry(attempt, feedback)
                continue
            slide = _preserve_confirmation_text(
                candidate.model_copy(update={"reveal_prompts": entry.reveal_prompts.copy()}), confirmed,
            )
            grade = critique_slide(slide, entry, chunks, slide_index=index, attempt=attempt,
                                   guidance=prepared.guidance, audience=prepared.audience, **confirmation_arg)
            record_usage({
                "agent": "verdict", "slide_index": index, "attempt": attempt,
                "passed": grade.passed, "problems": grade.problems,
                "time": datetime.now().isoformat(timespec="seconds"),
            })
            if grade.passed:
                break
            feedback = grade.problems
            if on_retry:
                on_retry(attempt, feedback)
        if slide is None:
            raise ValueError(f"Slide {index} failed contract 3 times - escalating to human review")
        flag = None
        if not grade.passed:
            flag = SlideNote(slide_index=index, note="; ".join(grade.problems))
            flags.append(flag)
        add_sources(slide, chunks)
        slides.append(slide)
        grades.append(grade)
        attempts.append(attempt)
        if on_slide:
            on_slide(index + 1, flag)
    return DeckDraft(Deck(title=prepared.outline.topic, slides=slides), grades, attempts, tuple(flags))


def _preserve_confirmation_text(slide, confirmed):
    existing = {*slide.bullets, *slide.reveal_prompts, *slide.speaker_notes.splitlines()}
    missing = [point for point in confirmed if point not in existing]
    if missing:
        slide = slide.model_copy(update={"speaker_notes": "\n".join((slide.speaker_notes, *missing))})
    return slide


def repair_draft_slide(draft, entry, slide_index, chunks, *, correction, attempt, notes_only=False,
                       audience="", guidance=(), confirmed_points=()):
    from src.agents.critic import critique_slide
    from src.agents.writer import add_sources, write_slide

    source_ids = {chunk["id"] for chunk in chunks}
    if not source_ids and not confirmed_points:
        return None, SlideGrade(passed=False, problems=["Add a relevant source passage to repair this slide."])

    current = draft.deck.slides[slide_index]
    confirmation_arg = {"confirmed_points": confirmed_points} if confirmed_points else {}
    slide = write_slide(entry, chunks, draft.grades[slide_index].problems,
                        slide_index=slide_index, attempt=attempt,
                        current_slide=current, correction=correction, audience=audience, notes_only=notes_only,
                        **confirmation_arg)
    if notes_only:
        citations = list(dict.fromkeys([*current.citations, *slide.citations]))
        slide = slide.model_copy(update={"title": current.title, "bullets": current.bullets.copy(),
                                        "time_minutes": current.time_minutes, "citations": citations})
    if (slide.title != entry.title or slide.time_minutes != entry.time_minutes
            or not slide.bullets or any(not bullet.strip() for bullet in slide.bullets) or not slide.speaker_notes.strip()):
        return None, SlideGrade(passed=False, problems=["The revision must keep the approved timing and include slide content."])
    problem = _reveal_answer_problem(entry, slide.bullets)
    if problem:
        return None, SlideGrade(passed=False, problems=[problem])
    if notes_only and current.reveal_prompts != entry.reveal_prompts:
        return None, SlideGrade(passed=False, problems=["The current questions differ from the approved reveal prompts."])
    if not confirmed_points and not source_ids.intersection(slide.citations):
        return None, SlideGrade(passed=False, problems=["The revision needs a citation to supporting evidence."])

    slide = slide.model_copy(update={"reveal_prompts": entry.reveal_prompts.copy()})
    slide = _preserve_confirmation_text(slide, confirmed_points)
    grade = critique_slide(slide, entry, chunks, slide_index=slide_index, attempt=attempt,
                           guidance=guidance, audience=audience, **confirmation_arg)
    if not grade.passed:
        return None, grade

    add_sources(slide, chunks)
    slides = draft.deck.slides.copy()
    slides[slide_index] = slide
    grades = draft.grades.copy()
    grades[slide_index] = grade
    attempts = draft.attempts.copy()
    attempts[slide_index] = attempt
    flags = tuple(flag for flag in draft.flags if flag.slide_index != slide_index)
    return DeckDraft(draft.deck.model_copy(update={"slides": slides}), grades, attempts, flags), grade


def rereview_deck(deck, prepared, *, on_slide=None):
    from src.agents.critic import critique_slide
    from src.llm import record_usage

    grades = []
    flags = []
    slides = zip(deck.slides, prepared.outline.entries, prepared.chunks, strict=True)
    for index, (slide, entry, chunks) in enumerate(slides):
        confirmed = prepared.confirmed_points(index)
        confirmation_arg = {"confirmed_points": confirmed} if confirmed else {}
        grade = critique_slide(slide, entry, chunks, slide_index=index, attempt=1,
                               guidance=prepared.guidance, audience=prepared.audience, **confirmation_arg)
        grades.append(grade)
        record_usage({
            "agent": "verdict", "action": "full_deck_slide_verdict", "slide_index": index,
            "attempt": 1, "passed": grade.passed, "problems": grade.problems,
            "time": datetime.now().isoformat(timespec="seconds"),
        })
        if not grade.passed:
            flags.append(SlideNote(slide_index=index, note="; ".join(grade.problems)))
        if on_slide:
            on_slide(index + 1)
    return DeckDraft(deck, grades, [1] * len(grades), tuple(flags))


def review_draft(draft, outline, *, audience="", teaching_instructions="", figure_credits=()):
    from src.agents.deck_review import review_lesson

    return replace(draft, lesson_review=review_lesson(
        draft.deck, outline, audience=audience, teaching_instructions=teaching_instructions,
        figure_credits=figure_credits,
    ))


def write_run_log(path, log):
    path.write_text(json.dumps(log, indent=2), encoding="utf-8")


def export_draft(draft, artifacts, log, *, on_rendered=None, selected_source=None, visual_reviews=(),
                 figures=(), instructor_confirmations=()):
    from hashlib import sha256
    from tempfile import TemporaryDirectory

    from src.packet import automatic_visual_summary, write_packet
    from src.reexport import validate_exported_figures
    from src.render import render_deck
    from src.review_context import validate_exported_presentation

    images, credits = zip(*figures, strict=True) if figures else ((), ())
    for credit in credits:
        expected_title = credit.get("slide_title")
        if expected_title and draft.deck.slides[credit["slide_number"] - 1].title != expected_title:
            raise ValueError("The final slide title does not match its approved figure record.")
    with TemporaryDirectory(dir=artifacts.deck.parent) as staging:
        staged = Path(staging) / artifacts.deck.name
        if images:
            render_deck(draft.deck, staged, images=images)
        else:
            render_deck(draft.deck, staged)
        validate_exported_presentation(draft.deck, staged)
        validate_exported_figures(staged, credits)
        if credits:
            log.append({"agent": "eir", "action": "powerpoint_design_reexport",
                        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "deck_sha256": sha256(staged.read_bytes()).hexdigest(), "layouts": {},
                        "image": credits[0], "additional_images": list(credits[1:]), "figure_layout_version": 1})
        staged.replace(artifacts.deck)
    if on_rendered:
        on_rendered()
    write_run_log(artifacts.log, log)
    write_packet(draft.deck, draft.grades, draft.attempts, artifacts.packet,
                 selected_source=selected_source, visual_reviews=visual_reviews, lesson_review=draft.lesson_review,
                 image_credits=credits, instructor_confirmations=instructor_confirmations,
                 visual_search=automatic_visual_summary(log, credits))
