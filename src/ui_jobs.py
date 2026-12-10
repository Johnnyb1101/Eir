from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
from shutil import copyfile
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

from anthropic import APIError
from requests import RequestException

from src.agents.deck_review import LessonReview
from src.contracts import Outline, RequestSpec, SlideGrade, SlideNote
from src.packet import automatic_visual_summary, write_packet
from src.pipeline import (
    DeckDraft, OutlineEvidence, PreparedOutline, RunArtifacts, attach_supplemental, build_deck, confirm_teaching_point,
    entry_points, export_draft, prepare_outline, recheck_entry, repair_draft_slide, rereview_deck, review_draft,
    write_run_log,
)
from src.reexport import figure_credits, load_image_records, restore_standard_figures, validate_exported_figures
from src.render import ImagePlacement
from src.review_context import ReviewInputsError, read_review_inputs, write_review_inputs
from src.source_pdf import SelectedPdf, SourcePdfError, UploadedSource, read_selected_pdf, read_source, reference_evidence
from src.supplemental import find_supplemental_sources, validate_reference_url
from src.visual_extract import PageReview, gap_review_pages, render_page, review_extracted_page


class RunConflict(RuntimeError):
    pass


@dataclass(frozen=True)
class VisualCandidate:
    id: str
    slide_number: int
    source_name: str
    source_location: str
    description: str
    preview: bytes = field(repr=False)
    source_sha256: str = ""
    findings: tuple[str, ...] = ()
    uncertainties: tuple[str, ...] = ()
    reuse_status: str = "Instructor reuse confirmation required"


@dataclass(frozen=True)
class RunSnapshot:
    id: str
    spec: RequestSpec
    status: str = "outlining"
    revision: int = 1
    message: str = "Preparing the outline."
    outline: Outline | None = None
    sources: tuple[OutlineEvidence, ...] = ()
    completed_slides: int = 0
    total_slides: int = 0
    flags: tuple[SlideNote, ...] = ()
    artifacts: RunArtifacts | None = None
    source_name: str | None = None
    source_warnings: tuple[str, ...] = ()
    source_extractor: str | None = None
    source_pages: int = 0
    reference_names: tuple[str, ...] = ()
    reviewing_page: int | None = None
    visual_message: str | None = None
    visual_reviews: tuple[PageReview, ...] = ()
    supplementing_slide: int | None = None
    supplemental_message: str | None = None
    repairing_slide: int | None = None
    repair_message: str | None = None
    repair_findings: tuple[str, ...] = ()
    rereview_available: bool = False
    review_verdicts: tuple[SlideGrade, ...] = ()
    repair_available: bool = True
    repair_pages_available: bool = True
    lesson_review: LessonReview | None = None
    reviewed_slides: tuple[int, ...] = ()
    source_options: tuple[tuple[str, int], ...] = ()
    visual_candidates: tuple[VisualCandidate, ...] = ()

    @property
    def outline_blocked(self):
        return any(evidence.blocked for evidence in self.sources)

    @property
    def evidence_gap_count(self):
        return sum(max(int(source.primary_gap), sum(point.blocked for point in source.teaching_points))
                   for source in self.sources)

    @property
    def repair_targets(self):
        targets = {flag.slide_index + 1 for flag in self.flags}
        if self.lesson_review is not None:
            targets.update(issue.slide_number for issue in self.lesson_review.issues if issue.slide_number is not None)
        return sorted(targets)


@dataclass(frozen=True)
class SavedRun:
    id: str
    title: str
    created_at: str
    artifacts: RunArtifacts
    flags: tuple[SlideNote, ...] = ()
    source_mode: str | None = None
    rereview_available: bool = False


@dataclass
class _Run:
    snapshot: RunSnapshot
    directory: Path
    log: list[dict] = field(default_factory=list)
    prepared: PreparedOutline | None = None
    source_path: Path | UploadedSource | None = None
    selected_source: SelectedPdf | None = None
    draft: DeckDraft | None = None
    reference_bundle_id: str | None = None
    reference_paths: tuple[Path | UploadedSource, ...] = ()
    retained_references: tuple[dict, ...] = ()
    source_documents: tuple[SelectedPdf, ...] = ()
    figures: tuple = ()
    auto_sources: bool = False
    automatic_visuals: bool = False


_ACTIVE = {"outlining", "awaiting_approval", "generating", "repairing", "rereviewing"}
_LOGGER = logging.getLogger(__name__)


def _event(agent, action, **details):
    return {"agent": agent, "action": action, **details,
            "time": datetime.now().astimezone().isoformat(timespec="seconds")}


def _paths(directory):
    return RunArtifacts(directory / "deck.pptx", directory / "review_packet.md",
                        directory / "run.json")


def _run_id():
    return f"{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:12]}"


def _source_input(value):
    return value if isinstance(value, UploadedSource) else Path(value).resolve()


def _read_run_source(value, extractor):
    if isinstance(value, Path) and value.suffix.casefold() == ".pdf":
        return read_selected_pdf(value, extractor=extractor)
    return read_source(value, extractor=extractor)


class RunManager:
    def __init__(self, output_root, *, automatic_visuals=False):
        self._output = Path(output_root).resolve()
        self._automatic_visuals = automatic_visuals
        self._lock = Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="eir-run")
        self._current: _Run | None = None

    def active_id(self):
        with self._lock:
            if self._current and self._current.snapshot.status in _ACTIVE:
                return self._current.snapshot.id
        return None

    def snapshot(self, run_id):
        with self._lock:
            return self._get(run_id).snapshot

    def start(self, spec, *, source_path=None, source_extractor="pypdf", reference_bundle_id=None,
              reference_paths=()):
        with self._lock:
            if self._current and self._current.snapshot.status in _ACTIVE:
                raise RunConflict("Finish or discard the current run before starting another.")
            if source_path is None and source_extractor not in {"pypdf", "auto"}:
                raise RunConflict("Choose a primary source to use a PDF text reader.")
            if reference_bundle_id is not None and (source_path is None or not self._bundle_id_valid(reference_bundle_id)):
                raise RunConflict("Choose a primary source and a saved run with verified references.")
            reference_paths = tuple(dict.fromkeys(_source_input(path) for path in reference_paths))
            if reference_paths and source_path is None:
                raise RunConflict("Choose a primary source before adding supporting references.")
            source_path = _source_input(source_path) if source_path is not None else None
            if source_path in reference_paths:
                raise RunConflict("Choose different files for the primary and supporting sources.")
            run_id = _run_id()
            directory = self._output / "runs" / run_id
            directory.mkdir(parents=True)
            source_name = source_path.name if source_path is not None else None
            run = _Run(RunSnapshot(run_id, spec.model_copy(deep=True), source_name=source_name,
                                   source_extractor=source_extractor if source_path is not None else None,
                                   reference_names=tuple(path.name for path in reference_paths)),
                       directory, source_path=source_path, reference_bundle_id=reference_bundle_id,
                       reference_paths=reference_paths, auto_sources=source_extractor == "auto")
            run.log.append(_event("human", "run_requested", request=spec.model_dump(mode="json")))
            self._current = run
            self._executor.submit(self._outline, run, None)
            return run_id

    @staticmethod
    def _bundle_id_valid(bundle_id):
        return isinstance(bundle_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", bundle_id) is not None

    def _load_bundle(self, bundle_id):
        if not self._bundle_id_valid(bundle_id):
            raise RunConflict("Choose a saved run with verified review inputs.")
        runs = self._output / "runs"
        bundle = runs / bundle_id
        artifacts = _paths(bundle)
        if (runs.resolve() != runs or bundle.resolve() != bundle or
                any(path.resolve() != path or not path.is_file()
                    for path in (artifacts.deck, artifacts.packet, artifacts.log))):
            raise RunConflict("The chosen review bundle is unavailable.")
        context = self._review_inputs_path(bundle_id)
        if not context.is_file():
            raise RunConflict("This run has no saved approved outline and verified excerpts.")
        return artifacts, read_review_inputs(context, artifacts.deck)

    def review_deck(self, bundle_id):
        with self._lock:
            if self._current and self._current.snapshot.status in _ACTIVE:
                raise RunConflict("Finish or discard the current run before starting a full-deck review.")
            artifacts, inputs = self._load_bundle(bundle_id)
            runs = self._output / "runs"
            log = list(self._read_events(artifacts.log))
            if not log:
                raise RunConflict("The chosen run's audit log could not be read.")

            source = inputs.source
            if (self._current and self._current.snapshot.artifacts == artifacts
                    and self._current.selected_source is not None
                    and self._current.selected_source.sha256 == source.sha256
                    and self._current.selected_source.extractor == source.extractor):
                source = self._current.selected_source
            run_id = _run_id()
            run = _Run(
                RunSnapshot(run_id, inputs.spec, status="rereviewing", message="Reviewing the saved PowerPoint.",
                            outline=inputs.outline, total_slides=len(inputs.deck.slides), flags=self._flags(log),
                            artifacts=artifacts, source_name=source.filename, source_warnings=source.warnings,
                            source_extractor=source.extractor, source_pages=source.page_count,
                            visual_reviews=inputs.visual_reviews, rereview_available=True,
                            repair_available=False, repair_pages_available=bool(source.pages)),
                runs / run_id, log=log, selected_source=source,
                prepared=PreparedOutline(inputs.outline, (), inputs.chunks, pinned_source=True,
                                         evidence_checked=any(event.get("action") == "outline_evidence_checked"
                                                              for event in log),
                                         audience=inputs.spec.audience, guidance=inputs.guidance,
                                         confirmations=inputs.instructor_confirmations),
            )
            run.log.append(_event("human", "full_deck_rereview_requested", source_bundle=bundle_id))
            self._current = run
            self._executor.submit(self._review_saved_deck, run, inputs.deck, inputs.deck_sha256)
            return run_id

    def revise(self, run_id, revision, feedback):
        feedback = feedback.strip()
        if not feedback:
            raise RunConflict("Enter revision feedback before requesting a new outline.")
        with self._lock:
            run = self._awaiting(run_id, revision)
            run.log.append(_event("human", "outline_rejected", note=feedback, revision=revision))
            run.prepared = None
            run.snapshot = replace(run.snapshot, status="outlining", revision=revision + 1,
                                   outline=None, sources=(), total_slides=0, supplemental_message=None, reviewed_slides=(),
                                   message="Revising the outline.")
            self._executor.submit(self._outline, run, feedback)

    def approve(self, run_id, revision, *, image_record=None, visual_selections=(), automatic_visuals=None):
        with self._lock:
            run = self._awaiting(run_id, revision)
            if run.snapshot.outline_blocked:
                raise RunConflict("Resolve the outline evidence gaps before approving.")
            figures = []
            if image_record is not None:
                images, credits = load_image_records(image_record, run.prepared.outline)
                figures.extend(zip(images, credits, strict=True))
            candidates = {candidate.id: candidate for candidate in run.snapshot.visual_candidates}
            selected_slides = set()
            for candidate_id in dict.fromkeys(visual_selections):
                if candidate_id not in candidates:
                    raise RunConflict("Choose visuals from the current outline revision.")
                candidate = candidates[candidate_id]
                if not candidate.preview:
                    raise RunConflict("Choose a visual that has an exportable preview.")
                number = candidate.slide_number
                if number in selected_slides:
                    raise RunConflict("Select one proposed visual per teaching slide.")
                selected_slides.add(number)
                credit = {"slide_number": number, "slide_title": run.prepared.outline.entries[number - 1].title,
                          "alt_text": candidate.description, "credit": f"{candidate.source_name} · {candidate.source_location}",
                          "source_sha256": candidate.source_sha256, "sha256": sha256(candidate.preview).hexdigest(),
                          "reuse_confirmed": True, "changes": "Instructor confirmed reuse of this source excerpt."}
                figures.append((ImagePlacement(number, candidate.preview, credit["alt_text"], credit["credit"], None),
                                credit))
            run.figures = tuple(figures)
            run.automatic_visuals = self._automatic_visuals if automatic_visuals is None else automatic_visuals
            if visual_selections:
                run.log.append(_event("human", "source_visual_reuse_confirmed", revision=revision,
                                      candidate_ids=list(dict.fromkeys(visual_selections))))
            run.log.append(_event("human", "outline_approved", revision=revision))
            run.snapshot = replace(run.snapshot, status="generating",
                                   message=f"Writing slide 1 of {run.snapshot.total_slides}.")
            self._executor.submit(self._generate, run)

    def discard(self, run_id, revision):
        with self._lock:
            run = self._awaiting(run_id, revision)
            run.log.append(_event("human", "outline_discarded", revision=revision))
            self._save_partial_log(run)
            run.prepared = None
            run.selected_source = None
            run.source_documents = ()
            run.source_path = None
            run.reference_paths = ()
            run.snapshot = replace(run.snapshot, status="discarded", message="Outline discarded.")

    def review_page(self, run_id, revision, page_number):
        from src.llm import config

        with self._lock:
            run = self._awaiting(run_id, revision)
            if run.selected_source is None:
                raise RunConflict("Select an original PDF to review a page visually.")
            if run.selected_source.extractor == "pptx":
                raise RunConflict("Use the PowerPoint slide previews for this source.")
            if not config.get("visual"):
                raise RunConflict("Configure a visual model before requesting a page review.")
            if type(page_number) is not int or not 1 <= page_number <= run.selected_source.page_count:
                raise RunConflict(f"Choose a PDF page from 1 to {run.selected_source.page_count}.")
            run.snapshot = replace(run.snapshot, reviewing_page=page_number,
                                   visual_message=f"Checking PDF page {page_number} against extracted text.")
            self._executor.submit(self._review, run, page_number)

    def find_references(self, run_id, revision, slide_number, reference_url=""):
        from src.llm import config

        with self._lock:
            run = self._awaiting(run_id, revision)
            if run.selected_source is None or config["provider"] not in {"anthropic", "openai"}:
                raise RunConflict("Select a primary source and configure Anthropic or OpenAI to look up references.")
            if type(slide_number) is not int or not 1 <= slide_number <= run.snapshot.total_slides:
                raise RunConflict(f"Choose a slide from 1 to {run.snapshot.total_slides}.")
            url = validate_reference_url(reference_url)
            run.snapshot = replace(run.snapshot, supplementing_slide=slide_number,
                                   supplemental_message=f"Looking for references for slide {slide_number}.")
            self._executor.submit(self._find_references, run, slide_number, url)

    def add_outline_pages(self, run_id, revision, slide_number, page_numbers):
        with self._lock:
            run = self._awaiting(run_id, revision)
            if run.selected_source is None or not run.prepared.evidence_checked:
                raise RunConflict("Choose a selected-PDF outline with evidence checks.")
            if type(slide_number) is not int or not 1 <= slide_number <= run.snapshot.total_slides:
                raise RunConflict("Choose a slide from this outline.")
            pages = {page.number: page for page in run.selected_source.pages}
            if not 1 <= len(page_numbers) <= 3 or any(type(n) is not int or n not in pages for n in page_numbers):
                raise RunConflict("Choose up to three PDF pages with extracted text.")
            additions = tuple(run.selected_source.as_evidence(pages[n]) for n in page_numbers)
            run.snapshot = replace(run.snapshot, supplementing_slide=slide_number,
                                   supplemental_message=f"Checking the selected pages for slide {slide_number}.")
            self._executor.submit(self._check_added_pages, run, slide_number, additions)

    @staticmethod
    def _point(run, slide_number, point_number):
        if type(slide_number) is not int or not 1 <= slide_number <= run.snapshot.total_slides:
            raise RunConflict("Choose a slide from this outline.")
        points = run.prepared.evidence[slide_number - 1].teaching_points
        if type(point_number) is not int or not 1 <= point_number <= len(points):
            raise RunConflict("Choose a teaching point from this slide.")
        return points[point_number - 1]

    def mark_slide_reviewed(self, run_id, revision, slide_number, value=True):
        with self._lock:
            run = self._awaiting(run_id, revision)
            if type(slide_number) is not int or not 1 <= slide_number <= run.snapshot.total_slides:
                raise RunConflict("Choose a slide from this outline.")
            reviewed = set(run.snapshot.reviewed_slides)
            if value:
                reviewed.add(slide_number)
            else:
                reviewed.discard(slide_number)
            run.log.append(_event("human", "slide_reviewed", revision=revision,
                                  slide_number=slide_number, reviewed=bool(value)))
            run.snapshot = replace(run.snapshot, reviewed_slides=tuple(sorted(reviewed)))

    def confirm_point(self, run_id, revision, slide_number, point_number):
        with self._lock:
            run = self._awaiting(run_id, revision)
            point = self._point(run, slide_number, point_number)
            if not point.blocked:
                raise RunConflict("Choose an unresolved teaching point to confirm.")
            prepared = confirm_teaching_point(run.prepared, slide_number - 1, point_number - 1)
            run.log.append(_event("human", "teaching_point_confirmed", revision=revision,
                                  slide_number=slide_number, point_number=point_number,
                                  wording=point.point, original_gap=point.gap))
            self._update_slide_evidence(run, prepared, slide_number, "Teaching point confirmed by the instructor.")

    def use_outline_passage(self, run_id, revision, slide_number, point_number, source_index, pages):
        with self._lock:
            run = self._awaiting(run_id, revision)
            self._point(run, slide_number, point_number)
            if type(source_index) is not int or not 0 <= source_index < len(run.source_documents):
                raise RunConflict("Choose a source from this run.")
            document = run.source_documents[source_index]
            if source_index:
                excerpts = {int(chunk["pages"]): chunk for chunk in reference_evidence(document)}
            else:
                excerpts = {page.number: document.as_evidence(page) for page in document.pages if page.text}
            if not 1 <= len(pages) <= 3 or any(type(n) is not int or n not in excerpts for n in pages):
                raise RunConflict("Choose up to three pages or slides that have readable text.")
            additions = tuple(excerpts[n] for n in pages)
            run.log.append(_event("human", "source_passage_selected", revision=revision, slide_number=slide_number,
                                  point_number=point_number, source=document.filename, pages=list(pages)))
            run.snapshot = replace(run.snapshot, supplementing_slide=slide_number,
                                   supplemental_message=f"Checking the selected passage for slide {slide_number}.")
            focus = (point_number, tuple(chunk["id"] for chunk in additions))
            self._executor.submit(self._check_added_pages, run, slide_number, additions, focus=focus)

    def revise_outline_point(self, run_id, revision, slide_number, point_number, text=None):
        with self._lock:
            run = self._awaiting(run_id, revision)
            old = self._point(run, slide_number, point_number)
            prepared = run.prepared
            index = slide_number - 1
            entry = prepared.outline.entries[index]
            required = entry.required_points.copy()
            changes = {}
            if text is not None:
                text = text.strip()
                if not text or len(text) > 2000:
                    raise RunConflict("Enter revised wording between 1 and 2,000 characters.")
            if point_number <= len(required):
                if text is None:
                    required.pop(point_number - 1)
                else:
                    required[point_number - 1] = text
                changes["required_points"] = required
            elif text is None:
                raise RunConflict("Revise a learning objective or reveal question with replacement wording.")
            elif point_number == len(required) + 1:
                changes["objective"] = text
            else:
                questions = entry.reveal_prompts.copy()
                questions[point_number - len(required) - 2] = text
                changes["reveal_prompts"] = questions
            revised = type(entry).model_validate({**entry.model_dump(), **changes})
            entries = prepared.outline.entries.copy()
            entries[index] = revised
            confirmations = tuple(tuple(point for point in prepared.confirmed_points(i) if point in entry_points(item))
                                  for i, item in enumerate(entries))
            prepared = replace(prepared, outline=prepared.outline.model_copy(update={"entries": entries}),
                               confirmations=confirmations)
            run.log.append(_event("human", "outline_point_changed", revision=revision, slide_number=slide_number,
                                  point_number=point_number, previous_wording=old.point, new_wording=text))
            run.snapshot = replace(run.snapshot, supplementing_slide=slide_number,
                                   supplemental_message=f"Rechecking slide {slide_number} after your edit.")
            self._executor.submit(self._check_added_pages, run, slide_number, (), prepared)

    def repair_slide(self, run_id, revision, slide_number, feedback="", *, page_numbers=(), reference_url="",
                     revised_title=None, notes_only=False):
        from src.llm import config

        with self._lock:
            try:
                run = self._get(run_id)
            except KeyError:
                raise RunConflict("This run is no longer current.") from None
            snapshot = run.snapshot
            if snapshot.status != "completed" or snapshot.revision != revision or run.draft is None:
                raise RunConflict("Refresh the current run before requesting a slide repair.")
            if type(slide_number) is not int or slide_number not in snapshot.repair_targets:
                raise RunConflict("Choose a slide that still needs review.")
            if revised_title is not None and (not isinstance(revised_title, str) or not revised_title.strip()
                                              or len(revised_title.strip()) > 160):
                raise RunConflict("Enter a slide title of 1 to 160 characters.")
            if notes_only and revised_title is not None:
                raise RunConflict("Choose a title revision or a notes-only repair.")
            if len(page_numbers) > 3 or any(type(number) is not int for number in page_numbers):
                raise RunConflict("Choose up to three PDF pages by number.")
            if page_numbers and run.selected_source is None:
                raise RunConflict("Additional pages require a selected CPG PDF.")
            url = validate_reference_url(reference_url)
            if url and (run.selected_source is None or config["provider"] != "anthropic"):
                raise RunConflict("Reference lookup requires a selected CPG PDF and Anthropic.")

            chunks = list(run.prepared.chunks[slide_number - 1])
            pages = {page.number: page for page in run.selected_source.pages} if page_numbers else {}
            for number in page_numbers:
                if number not in pages:
                    raise RunConflict(f"PDF page {number} is unavailable as extracted text.")
                chunks.append(run.selected_source.as_evidence(pages[number]))

            human_feedback = feedback.strip()
            findings = []
            if snapshot.lesson_review is not None:
                findings = [issue.message for issue in snapshot.lesson_review.issues if issue.slide_number == slide_number]
            correction = "\n".join(filter(None, (human_feedback, *findings)))
            if notes_only:
                correction = "\n".join(filter(None, (correction, "Revise only the speaker notes.")))
            attempt = run.draft.attempts[slide_number - 1] + 1 + sum(
                event.get("action") == "slide_repair_requested" and event["slide_number"] == slide_number
                for event in run.log
            )
            run.log.append(_event("human", "slide_repair_requested", slide_number=slide_number,
                                  note=human_feedback, lesson_findings=findings,
                                  revised_title=revised_title.strip() if revised_title else None,
                                  notes_only=notes_only,
                                  added_pages=list(page_numbers), reference_url=url,
                                  revision=revision + 1, attempt=attempt))
            run.snapshot = replace(snapshot, status="repairing", revision=revision + 1,
                                   repairing_slide=slide_number, repair_findings=(), repair_message=None,
                                   message=f"Fixing and re-reviewing slide {slide_number}.")
            self._executor.submit(self._repair, run, slide_number, chunks, correction, url, attempt,
                                  revised_title, notes_only)

    def _get(self, run_id):
        if self._current is None or self._current.snapshot.id != run_id:
            raise KeyError(run_id)
        return self._current

    def _awaiting(self, run_id, revision):
        try:
            run = self._get(run_id)
        except KeyError:
            raise RunConflict("This run is no longer active.") from None
        if run.snapshot.status != "awaiting_approval" or run.snapshot.revision != revision:
            raise RunConflict("The outline has changed or was already acted on. Refresh and review it again.")
        if run.snapshot.reviewing_page is not None:
            raise RunConflict("Wait for the active visual check to finish.")
        if run.snapshot.supplementing_slide is not None:
            raise RunConflict("Wait for the active reference lookup to finish.")
        return run

    def _outline(self, run, feedback):
        try:
            from src.llm import capture_usage_log, config

            if feedback is None:
                run.log.append(_event("eir", "provider_selected", provider=config["provider"],
                                      model=config["model"]))
                if run.source_path is not None:
                    extractor = run.snapshot.source_extractor
                    try:
                        run.selected_source = _read_run_source(run.source_path, extractor)
                    except SourcePdfError as error:
                        raise SourcePdfError(f"{run.snapshot.source_name}: {error}") from error
                    sources = {}
                    if run.reference_bundle_id is not None:
                        _, saved = self._load_bundle(run.reference_bundle_id)
                        if saved.source.sha256 != run.selected_source.sha256:
                            raise RunConflict("Choose a reference bundle with the same selected PDF.")
                        sources = {chunk["id"]: chunk for group in saved.chunks for chunk in group
                                   if chunk.get("kind") == "supplemental"}
                        run.log.append(_event("eir", "saved_references_selected", source_bundle=run.reference_bundle_id,
                                              count=len(sources)))
                    reference_warnings = []
                    documents = [run.selected_source]
                    hashes = {run.selected_source.sha256}
                    for path in run.reference_paths:
                        try:
                            reference = _read_run_source(path, extractor)
                        except SourcePdfError as error:
                            raise SourcePdfError(f"{path.name}: {error}") from error
                        if reference.sha256 == run.selected_source.sha256:
                            raise RunConflict(f"{path.name} matches the primary source. Choose a different reference.")
                        if reference.sha256 in hashes:
                            continue
                        hashes.add(reference.sha256)
                        documents.append(reference)
                        chunks = reference_evidence(reference)
                        sources.update((chunk["id"], chunk) for chunk in chunks)
                        reference_warnings.extend(f"{reference.filename}: {warning}" for warning in reference.warnings)
                        run.log.append(_event("eir", "local_reference_selected", filename=reference.filename,
                                              sha256=reference.sha256, extractor=reference.extractor,
                                              warnings=reference.warnings))
                    run.retained_references = tuple(sources.values())
                    run.source_documents = tuple(documents)
                    run.log.append(_event("eir", "source_selected", source_mode="selected_pdf",
                                          filename=run.selected_source.filename, sha256=run.selected_source.sha256,
                                          extractor=run.selected_source.extractor,
                                          warnings=run.selected_source.warnings))
                    with self._lock:
                        run.snapshot = replace(run.snapshot, source_warnings=(*run.selected_source.warnings,
                                                                            *reference_warnings),
                                               source_pages=run.selected_source.page_count,
                                               source_extractor=run.selected_source.extractor,
                                               source_options=tuple((doc.filename, doc.page_count) for doc in documents))
                else:
                    run.log.append(_event("eir", "source_selected", source_mode="indexed"))
            with capture_usage_log(run.log):
                prepared = prepare_outline(run.snapshot.spec, feedback, selected_source=run.selected_source,
                                           supplemental=run.retained_references)
                if run.source_documents and (run.auto_sources or any(doc.extractor == "pptx"
                                                                  for doc in run.source_documents)):
                    prepared = self._enrich_outline(run, prepared, config, lookup=feedback is None)
        except Exception as error:
            self._fail(run, "preparing the outline", error)
            return
        with self._lock:
            run.prepared = prepared
            if prepared.evidence_checked:
                self._log_outline_evidence(run, prepared, run.snapshot.revision)
            run.snapshot = replace(run.snapshot, status="awaiting_approval", outline=prepared.outline,
                                   sources=prepared.evidence, total_slides=len(prepared.outline.entries),
                                   message="Review and approve the outline to continue.")

    @staticmethod
    def _log_outline_evidence(run, prepared, revision):
        run.log.append(_event("eir", "outline_evidence_checked", revision=revision,
                              outline=prepared.outline.model_dump(mode="json"),
                              evidence=[asdict(evidence) for evidence in prepared.evidence]))

    def _enrich_outline(self, run, prepared, config, *, lookup):
        from src.source_pptx import presentation_image_candidates

        candidates = []
        inspected = set()
        primary_reviews = {review.page_number: review for review in run.snapshot.visual_reviews}
        with self._lock:
            run.snapshot = replace(run.snapshot, message="Checking for missing evidence and relevant visuals.")

        # Limit automatic network calls per outline. Remaining gaps stay actionable in the review form.
        if lookup and prepared.evidence_checked and config["provider"] in {"anthropic", "openai"}:
            gaps = [(i, row) for i, evidence in enumerate(prepared.evidence)
                    for row in evidence.teaching_points if row.blocked and not row.requires_primary]
            for index, row in gaps[:2]:
                entry = prepared.outline.entries[index]
                query = entry.model_copy(update={"objective": row.point, "required_points": [], "reveal_prompts": []})
                try:
                    result = find_supplemental_sources(query)
                    run.log.append(_event("eir", "automatic_supplemental_lookup", slide_number=index + 1,
                                          results=len(result.chunks), leads=result.leads, errors=result.errors))
                    if result.chunks:
                        prepared = attach_supplemental(prepared, index, result,
                                                       primary_candidates=run.retained_references)
                        retained = {chunk["id"]: chunk for chunk in (*run.retained_references, *result.chunks)}
                        run.retained_references = tuple(retained.values())
                except (OSError, ValueError, APIError, RequestException) as error:
                    run.log.append(_event("eir", "automatic_supplemental_lookup_failed", slide_number=index + 1,
                                          error_type=type(error).__name__))

        for index, entry in enumerate(prepared.outline.entries, 1):
            for source in run.source_documents:
                is_pptx = source.extractor == "pptx"
                if is_pptx:
                    visual_pages = {page.number for page in source.pages if page.visual_candidates}
                    anchors = [int(chunk["pages"]) for chunk in source.evidence_for(entry)]
                    pages = tuple(dict.fromkeys(p for n in anchors for p in (n, n + 1, n - 1)
                                                if p in visual_pages))
                else:
                    pages = gap_review_pages(source, entry, limit=1)
                for page in pages:
                    location = f"{'Slide' if is_pptx else 'PDF page'} {page}"
                    key = (source.sha256, page)
                    if key in inspected or len(inspected) >= 4:
                        continue
                    inspected.add(key)
                    findings = uncertainties = ()
                    try:
                        if is_pptx:
                            pictures = presentation_image_candidates(source, page)
                            findings = next(p.visual_candidates for p in source.pages if p.number == page)
                        else:
                            image, _ = render_page(source.pdf_bytes, page)
                            pictures = ((location, image, f"Source document preview, {location}"),)
                            if config.get("visual"):
                                review = review_extracted_page(source, page)
                                findings, uncertainties = review.missing, review.uncertainties
                                if source is run.selected_source:
                                    primary_reviews[page] = review
                                run.log.append(_event("eir", "visual_review", **asdict(review)))
                    except (OSError, ValueError, APIError, RequestException) as error:
                        run.log.append(_event("eir", "automatic_visual_check_failed", slide_number=index,
                                              source=source.filename, page_number=page, error_type=type(error).__name__))
                        continue
                    for label, preview, alt in pictures[:1]:
                        candidates.append(VisualCandidate(uuid4().hex, index, source.filename, location,
                                                          alt or label, preview, source.sha256, findings, uncertainties))
                    if not pictures and findings:
                        candidates.append(VisualCandidate(uuid4().hex, index, source.filename, location,
                                                          "Table or chart in the source slide", b"", source.sha256,
                                                          findings, (), "Review in the original presentation"))
        with self._lock:
            run.snapshot = replace(run.snapshot, visual_candidates=tuple(candidates),
                                   visual_reviews=tuple(primary_reviews[p] for p in sorted(primary_reviews)))
        return prepared

    def _update_slide_evidence(self, run, prepared, slide_number, message):
        changed = run.prepared.outline.entries[slide_number - 1] != prepared.outline.entries[slide_number - 1]
        run.prepared = prepared
        revision = run.snapshot.revision + 1
        if prepared.evidence_checked:
            self._log_outline_evidence(run, prepared, revision)
        run.snapshot = replace(run.snapshot, outline=prepared.outline, sources=prepared.evidence, revision=revision,
                               reviewed_slides=tuple(n for n in run.snapshot.reviewed_slides if n != slide_number),
                               visual_candidates=tuple(candidate for candidate in run.snapshot.visual_candidates
                                                       if not changed or candidate.slide_number != slide_number),
                               supplementing_slide=None, supplemental_message=message)

    def _check_added_pages(self, run, slide_number, additions, candidate=None, *, focus=None):
        from src.llm import capture_usage_log

        try:
            with capture_usage_log(run.log):
                prepared = recheck_entry(candidate or run.prepared, slide_number - 1,
                                         (*additions, *run.retained_references), **({"focus": focus} if focus else {}))
        except (OSError, ValueError, APIError, RequestException) as error:
            _LOGGER.warning("Outline evidence recheck failed for run %s (%s)", run.snapshot.id, type(error).__name__)
            with self._lock:
                run.snapshot = replace(run.snapshot, supplementing_slide=None,
                                       supplemental_message="Could not check those pages. Try again or revise the outline.")
            return
        with self._lock:
            self._update_slide_evidence(run, prepared, slide_number, f"Evidence checks updated for slide {slide_number}.")

    def _review(self, run, page_number):
        from src.llm import capture_usage_log

        try:
            with capture_usage_log(run.log):
                review = review_extracted_page(run.selected_source, page_number)
        except Exception as error:
            kind = type(error).__name__
            _LOGGER.error("Visual review failed for Eir run %s page %s (%s)", run.snapshot.id, page_number, kind)
            run.log.append(_event("eir", "visual_review_failed", page_number=page_number, error_type=kind))
            message = f"Visual check for PDF page {page_number} failed ({kind})."
            if kind == "OpenAIProviderError":
                message += f" {error}"
            with self._lock:
                run.snapshot = replace(run.snapshot, reviewing_page=None, visual_message=message)
            return

        run.log.append(_event("eir", "visual_review", **asdict(review)))
        with self._lock:
            reviews = {item.page_number: item for item in run.snapshot.visual_reviews}
            reviews[page_number] = review
            run.snapshot = replace(run.snapshot, reviewing_page=None,
                                   visual_reviews=tuple(reviews[number] for number in sorted(reviews)),
                                   visual_message=f"Unreviewed findings are ready for PDF page {page_number}.")

    def _find_references(self, run, slide_number, reference_url):
        from src.llm import capture_usage_log

        slide_index = slide_number - 1
        entry = run.prepared.outline.entries[slide_index]
        try:
            with capture_usage_log(run.log):
                result = find_supplemental_sources(entry, reference_url=reference_url)
                prepared = attach_supplemental(run.prepared, slide_index, result,
                                               primary_candidates=run.retained_references)
        except Exception as error:
            kind = type(error).__name__
            _LOGGER.error("Reference lookup failed for Eir run %s slide %s (%s)",
                          run.snapshot.id, slide_number, kind)
            run.log.append(_event("eir", "supplemental_lookup_failed", slide_number=slide_number, error_type=kind))
            with self._lock:
                run.snapshot = replace(run.snapshot, supplementing_slide=None,
                                       supplemental_message=f"Reference lookup for slide {slide_number} failed ({kind}).")
            return

        run.log.append(_event("eir", "supplemental_lookup", slide_number=slide_number,
                              revision=run.snapshot.revision, reference_url=reference_url, chunks=result.chunks,
                              leads=result.leads, errors=result.errors))
        if result.chunks:
            message = f"Verified evidence for slide {slide_number} is ready to review."
        elif result.errors:
            message = f"Reference lookup for slide {slide_number} was incomplete. Try again or approve the outline."
        else:
            message = f"No source excerpts could be verified for slide {slide_number}."
        with self._lock:
            retained = {chunk["id"]: chunk for chunk in (*run.retained_references, *result.chunks)}
            run.retained_references = tuple(retained.values())
            self._update_slide_evidence(run, prepared, slide_number, message)

    def _review_inputs_path(self, bundle_id):
        folder = self._output / ".review-inputs"
        path = folder / f"{bundle_id}.json"
        if folder.resolve() != folder or path.resolve() != path:
            raise ReviewInputsError("The saved review inputs resolve outside the local review storage.")
        return path

    def _persist_review_inputs(self, run, draft, prepared, deck_path, directory, *, required=False):
        if run.selected_source is None:
            return False
        try:
            destination = self._review_inputs_path(directory.name)
            destination.parent.mkdir(exist_ok=True)
            with TemporaryDirectory(dir=destination.parent) as staging:
                temporary = Path(staging) / "review-inputs.json"
                write_review_inputs(temporary, deck_path, spec=run.snapshot.spec, outline=prepared.outline,
                                    deck=draft.deck, source=run.selected_source, chunks=prepared.chunks,
                                    visual_reviews=run.snapshot.visual_reviews, guidance=prepared.guidance,
                                    instructor_confirmations=prepared.confirmations)
                temporary.replace(destination)
        except (OSError, ReviewInputsError) as error:
            if required:
                raise
            _LOGGER.warning("Could not preserve review inputs for Eir run %s (%s)",
                            run.snapshot.id, type(error).__name__)
            return False
        return True

    def _publish_review_bundle(self, run, draft, prepared, deck_path, directory, *, inputs_required=False):
        saved = self._persist_review_inputs(run, draft, prepared, deck_path, directory,
                                            required=inputs_required)
        try:
            deck_path.parent.rename(directory)
        except OSError:
            if saved:
                try:
                    self._review_inputs_path(directory.name).unlink(missing_ok=True)
                except (OSError, ReviewInputsError):
                    _LOGGER.warning("Could not remove review inputs for unpublished bundle %s", directory.name)
            raise
        return saved

    def _generate(self, run):
        def update_progress(completed, flag):
            with self._lock:
                total = run.snapshot.total_slides
                message = f"Writing slide {completed + 1} of {total}."
                if completed == total:
                    message = "Checking the slides as a complete lesson."
                flags = run.snapshot.flags + ((flag,) if flag else ())
                run.snapshot = replace(run.snapshot, completed_slides=completed,
                                       flags=flags, message=message)

        stage = "generating slides"
        try:
            from src.llm import capture_usage_log

            with capture_usage_log(run.log):
                draft = build_deck(run.prepared, on_slide=update_progress)
                if run.automatic_visuals:
                    from src.automatic_visuals import find_automatic_visuals

                    with self._lock:
                        run.snapshot = replace(run.snapshot, message="Finding and verifying visuals for the finished slides.")
                    visuals = find_automatic_visuals(
                        draft.deck, run.prepared.outline, run.source_documents, audience=run.snapshot.spec.audience,
                        occupied=tuple(credit["slide_number"] for _, credit in run.figures),
                    )
                    run.figures += visuals.figures
                    run.log.append(_event("eir", "automatic_visuals_checked", added=len(visuals.figures),
                                          notes=visuals.notes))
                    with self._lock:
                        run.snapshot = replace(run.snapshot, message="Checking the slides as a complete lesson.")
                draft = self._review_lesson(run, draft, credits=tuple(credit for _, credit in run.figures))
            stage = "exporting the review files"
            artifacts = _paths(run.directory)
            with TemporaryDirectory(dir=run.directory) as staging:
                staged = _paths(Path(staging))
                export_draft(draft, staged, run.log, selected_source=run.selected_source,
                             visual_reviews=run.snapshot.visual_reviews, figures=run.figures,
                             instructor_confirmations=run.prepared.confirmations)
                saved = self._persist_review_inputs(run, draft, run.prepared, staged.deck, run.directory)
                staged.deck.replace(artifacts.deck)
                staged.packet.replace(artifacts.packet)
                staged.log.replace(artifacts.log)
        except Exception as error:
            self._fail(run, stage, error)
            return
        with self._lock:
            self._keep_repair_context(run, draft)
            run.snapshot = replace(run.snapshot, status="completed", message="Draft files are ready.",
                                   artifacts=artifacts, flags=draft.flags, rereview_available=saved,
                                   lesson_review=draft.lesson_review)

    @staticmethod
    def _review_lesson(run, draft, outline=None, *, credits=()):
        draft = review_draft(draft, outline if outline is not None else run.prepared.outline,
                             audience=run.snapshot.spec.audience,
                             teaching_instructions=run.snapshot.spec.teaching_instructions, figure_credits=credits)
        run.log.append(_event("eir", "whole_lesson_review", **asdict(draft.lesson_review)))
        return draft

    @staticmethod
    def _keep_repair_context(run, draft):
        open_issues = draft.lesson_review and any(issue.slide_number is not None for issue in draft.lesson_review.issues)
        run.draft = draft if draft.flags or open_issues else None
        if run.draft is None:
            run.prepared = None
            run.selected_source = None

    def _repair(self, run, slide_number, chunks, correction, reference_url, attempt, revised_title, notes_only):
        from src.llm import capture_usage_log

        index = slide_number - 1
        entry = run.prepared.outline.entries[index]
        if revised_title is not None:
            entry = entry.model_copy(update={"title": revised_title.strip()})
        stage = "reviewing the revision"
        try:
            with capture_usage_log(run.log):
                if reference_url:
                    stage = "verifying the reference"
                    references = find_supplemental_sources(entry, reference_url=reference_url)
                    run.log.append(_event("eir", "repair_reference_lookup", slide_number=slide_number,
                                          chunks=references.chunks, leads=references.leads, errors=references.errors))
                    if not references.chunks:
                        self._repair_rejected(run, slide_number, ("No supplemental excerpts could be verified. Try another reference or CPG page.",))
                        return
                    chunks.extend(references.chunks)
                stage = "reviewing the revision"
                evidence = {chunk["id"]: chunk for chunk in chunks}
                ordered = sorted(evidence.values(), key=lambda chunk: chunk.get("kind") == "supplemental")
                draft, grade = repair_draft_slide(run.draft, entry, index, ordered,
                                                 correction=correction, attempt=attempt, notes_only=notes_only,
                                                 audience=run.snapshot.spec.audience,
                                                 guidance=(*run.prepared.guidance, *run.retained_references),
                                                 **({"confirmed_points": run.prepared.confirmed_points(index)}
                                                    if run.prepared.confirmed_points(index) else {}))
            run.log.append(_event("eir", "slide_repair_reviewed", slide_number=slide_number, attempt=attempt,
                                  passed=grade.passed, problems=grade.problems))
            if draft is None:
                self._repair_rejected(run, slide_number, grade.problems)
                return
            stage = "saving the revised files"
            prepared_chunks = list(run.prepared.chunks)
            prepared_chunks[index] = ordered
            entries = run.prepared.outline.entries.copy()
            entries[index] = entry
            outline = run.prepared.outline.model_copy(update={"entries": entries})
            prepared = replace(run.prepared, outline=outline, chunks=tuple(prepared_chunks))
            directory = run.directory.with_name(f"{run.directory.name}-repair-{run.snapshot.revision}")
            with TemporaryDirectory(dir=run.directory) as staging:
                bundle = Path(staging) / "bundle"
                bundle.mkdir()
                try:
                    figures = restore_standard_figures(run.snapshot.artifacts.deck, run.log, Path(staging))
                except ValueError as error:
                    raise RunConflict(str(error)) from error
                prior = run.draft.deck.slides[index]
                revised = draft.deck.slides[index]
                if (prior.title, prior.bullets, prior.reveal_prompts) != (
                    revised.title, revised.bullets, revised.reveal_prompts
                ):
                    figures = tuple((placement, credit) for placement, credit in figures
                                    if credit["slide_number"] != slide_number or not credit.get("automatic"))
                with capture_usage_log(run.log):
                    draft = self._review_lesson(run, draft, outline, credits=tuple(credit for _, credit in figures))
                audit = [*run.log, _event("verdict", "slide_repaired", slide_index=index, attempt=attempt,
                                          passed=True, problems=[], previous_bundle=run.snapshot.artifacts.deck.parent.name,
                                          primary_pages=[chunk["pages"] for chunk in ordered
                                                         if chunk.get("kind") != "supplemental"])]
                export_draft(draft, _paths(bundle), audit, selected_source=run.selected_source,
                             visual_reviews=run.snapshot.visual_reviews, figures=figures,
                             instructor_confirmations=prepared.confirmations)
                saved = self._publish_review_bundle(run, draft, prepared, _paths(bundle).deck, directory)
        except Exception as error:
            kind = type(error).__name__
            _LOGGER.error("Slide repair failed for Eir run %s slide %s while %s (%s)",
                          run.snapshot.id, slide_number, stage, kind)
            problem = str(error) if isinstance(error, RunConflict) or kind == "OpenAIProviderError" else f"Eir stopped while {stage} ({kind})."
            self._repair_rejected(run, slide_number, (problem,))
            return

        with self._lock:
            run.log = audit
            run.prepared = prepared
            self._keep_repair_context(run, draft)
            run.snapshot = replace(run.snapshot, status="completed", artifacts=_paths(directory),
                                   outline=prepared.outline,
                                   flags=draft.flags, repairing_slide=None,
                                   rereview_available=saved, review_verdicts=(), lesson_review=draft.lesson_review,
                                   message="Revised draft files are ready.",
                                   repair_message=f"Slide {slide_number} passed re-review. Revised files are ready.")

    def _repair_rejected(self, run, slide_number, problems):
        run.log.append(_event("eir", "slide_repair_rejected", slide_number=slide_number, problems=list(problems)))
        self._save_partial_log(run)
        with self._lock:
            run.snapshot = replace(run.snapshot, status="completed", repairing_slide=None,
                                   message="Current draft files are ready.",
                                   repair_message=f"Slide {slide_number} was not replaced.",
                                   repair_findings=tuple(problems))

    def _review_saved_deck(self, run, deck, expected_sha):
        from src.llm import capture_usage_log, config

        def update_progress(completed):
            with self._lock:
                run.snapshot = replace(run.snapshot, completed_slides=completed)

        stage = "opening the saved PowerPoint"
        try:
            with TemporaryDirectory(dir=run.directory.parent) as staging:
                bundle = Path(staging) / "bundle"
                bundle.mkdir()
                staged = _paths(bundle)
                copyfile(run.snapshot.artifacts.deck, staged.deck)
                if sha256(staged.deck.read_bytes()).hexdigest() != expected_sha:
                    raise ReviewInputsError("The saved PowerPoint changed. Select its matching review bundle.")
                credits = figure_credits(run.log, expected_sha)
                validate_exported_figures(staged.deck, credits)
                stage = "re-reviewing the slides"
                run.log.append(_event("eir", "full_deck_rereview_started", provider=config["provider"],
                                      model=config["model"], deck_sha256=expected_sha,
                                      primary_source_sha256=run.selected_source.sha256,
                                      extractor=run.selected_source.extractor, visual_notes_excluded=True))
                with capture_usage_log(run.log):
                    draft = rereview_deck(deck, run.prepared, on_slide=update_progress)
                    draft = self._review_lesson(run, draft, credits=credits)
                stage = "saving the new review files"
                passed = len(draft.grades) - len(draft.flags)
                run.log.append(_event("eir", "full_deck_rereview_completed", reviewed=len(draft.grades),
                                      passed=passed, deck_sha256=expected_sha))
                write_packet(draft.deck, draft.grades, draft.attempts, staged.packet,
                             selected_source=run.selected_source, visual_reviews=run.snapshot.visual_reviews,
                             full_deck_review=True, lesson_review=draft.lesson_review,
                             image_credits=credits, instructor_confirmations=run.prepared.confirmations,
                             visual_search=automatic_visual_summary(run.log, credits))
                write_run_log(staged.log, run.log)
                self._publish_review_bundle(run, draft, run.prepared, staged.deck, run.directory,
                                            inputs_required=True)
        except Exception as error:
            kind = type(error).__name__
            _LOGGER.error("Full-deck review failed for Eir run %s while %s (%s)", run.snapshot.id, stage, kind)
            problem = str(error) if isinstance(error, ReviewInputsError) or kind == "OpenAIProviderError" else (
                f"Eir stopped while {stage} ({kind})."
            )
            with self._lock:
                run.snapshot = replace(run.snapshot, status="completed", message=f"Full-deck review failed. {problem}")
            return

        with self._lock:
            self._keep_repair_context(run, draft)
            run.snapshot = replace(run.snapshot, status="completed", artifacts=_paths(run.directory),
                                   flags=draft.flags, review_verdicts=tuple(draft.grades),
                                   repair_available=run.draft is not None, lesson_review=draft.lesson_review,
                                   message=f"Full-deck re-review complete. {passed} of {len(draft.grades)} slides passed.")

    def _save_partial_log(self, run):
        try:
            write_run_log(run.directory / "partial-usage.json", run.log)
        except OSError as error:
            _LOGGER.error("Could not save Eir run %s log (%s)", run.snapshot.id, type(error).__name__)

    def _fail(self, run, stage, error):
        error_type = type(error).__name__
        _LOGGER.error("Eir run %s stopped while %s (%s)", run.snapshot.id, stage, error_type)
        run.log.append(_event("eir", "run_failed", stage=stage, error_type=error_type))
        self._save_partial_log(run)
        message = f"Eir stopped while {stage} ({error_type})."
        if isinstance(error, (SourcePdfError, RunConflict, ReviewInputsError)) or error_type == "OpenAIProviderError":
            message = str(error)
        elif error_type == "AuthenticationError":
            message = "Anthropic rejected the configured key. Check the Windows user environment and restart Eir."
        elif error_type in {"APIConnectionError", "APITimeoutError", "ConnectionError", "ReadTimeout"}:
            message = "Eir lost its connection to the configured provider. Check that the provider is reachable."
        with self._lock:
            run.prepared = None
            run.selected_source = None
            run.snapshot = replace(run.snapshot, status="failed", message=message)

    def history(self):
        saved = []
        runs = self._output / "runs"
        if runs.resolve().parent == self._output:
            for directory in runs.iterdir() if runs.is_dir() else ():
                if directory.is_dir() and directory.resolve().parent == runs:
                    self._collect(saved, directory, _paths(directory))
        for directory in self._output.glob("benchmark-*"):
            if not directory.is_dir() or directory.resolve().parent != self._output:
                continue
            for deck in directory.glob("deck_*.pptx"):
                stamp = deck.stem.removeprefix("deck_")
                artifacts = RunArtifacts(deck, directory / f"review_packet_{stamp}.md",
                                         directory / f"run_{stamp}.json")
                self._collect(saved, directory, artifacts, f"{directory.name}/{stamp}")
        return [entry for _, entry in sorted(saved, key=lambda pair: pair[0], reverse=True)]

    def _collect(self, saved, directory, artifacts, run_id=None):
        files = (artifacts.deck, artifacts.packet, artifacts.log)
        try:
            if not all(path.is_file() and path.resolve().parent == directory.resolve()
                       for path in files):
                return
            with artifacts.packet.open(encoding="utf-8") as packet:
                heading = packet.readline(512).strip()
            title = directory.name
            if heading.startswith("# Review Packet: "):
                title = heading.removeprefix("# Review Packet: ")
            modified = artifacts.log.stat().st_mtime
        except (OSError, UnicodeError):
            return
        date = datetime.fromtimestamp(modified).astimezone().strftime("%Y-%m-%d %H:%M")
        events = self._read_events(artifacts.log)
        flags = self._flags(events)
        mode = next((event["source_mode"].replace("-", "_") for event in events
                     if isinstance(event.get("source_mode"), str)), None)
        try:
            rereview_available = run_id is None and self._review_inputs_path(directory.name).is_file()
        except (OSError, ReviewInputsError):
            rereview_available = False
        saved.append((modified, SavedRun(run_id or directory.name, title, date, artifacts, flags, mode,
                                         rereview_available)))

    @staticmethod
    def _read_events(log_path):
        try:
            events = json.loads(log_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ()
        return tuple(event for event in events if isinstance(event, dict)) if isinstance(events, list) else ()

    @staticmethod
    def _flags(events):
        last_verdicts = {}
        for event in events:
            if event.get("agent") == "verdict":
                index = event.get("slide_index")
                if isinstance(index, int) and index >= 0:
                    last_verdicts[index] = event
        return tuple(
            SlideNote(slide_index=index, note="; ".join(map(str, verdict["problems"])))
            for index, verdict in sorted(last_verdicts.items())
            if verdict.get("passed") is False and isinstance(verdict.get("problems"), list)
        )
