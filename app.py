"""Local review interface for Eir training runs."""

from pathlib import Path

import streamlit as st

from src.contracts import RequestSpec
from src.source_pdf import MAX_SOURCE_BYTES, UploadedSource, list_source_files
from src.ui_jobs import RunConflict, RunManager


OUTPUT_ROOT = Path(__file__).resolve().parent / "output"
RETRIEVAL_STATUS = {
    "SOURCED": "Related material retrieved",
    "PARTLY SOURCED": "Related material and outside leads",
    "UNSOURCED": "No material retrieved",
}
SOURCE_LABELS = {"indexed": "Indexed documents", "selected_pdf": "Selected source"}

st.set_page_config(page_title="Eir | Training review", page_icon="📋", layout="wide")


@st.cache_resource
def run_manager() -> RunManager:
    return RunManager(OUTPUT_ROOT, automatic_visuals=True)


def show_error(error: Exception) -> None:
    st.error("The action could not be completed.")
    st.text(str(error))


def show_artifacts(artifacts, *, key_prefix: str) -> None:
    st.subheader("Download review files")
    for label, path, mime in (
        ("PowerPoint deck", artifacts.deck, "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
        ("Review packet", artifacts.packet, "text/markdown"),
        ("Audit log", artifacts.log, "application/json"),
    ):
        try:
            data = path.read_bytes()
        except OSError:
            st.warning(f"{label} is unavailable on disk.")
            continue
        st.download_button(
            label,
            data=data,
            file_name=path.name,
            mime=mime,
            key=f"{key_prefix}-{label}",
        )


def show_flags(flags) -> None:
    if flags:
        st.subheader("Review flags")
        for flag in flags:
            st.text(f"Slide {flag.slide_index + 1} · {flag.note}")


def show_outline(manager: RunManager, snapshot) -> None:
    if snapshot.outline is None:
        return
    st.subheader("Proposed outline")
    st.caption("Check each slide’s timing, objective, teaching points, and supporting passages before generating PowerPoint.")
    if snapshot.supplemental_message:
        st.text(snapshot.supplemental_message)
    busy = review_in_progress(snapshot)
    for number, entry in enumerate(snapshot.outline.entries, start=1):
        index = number - 1
        with st.container(border=True):
            st.markdown(f'<span id="outline-slide-{number}"></span>', unsafe_allow_html=True)
            st.text(f"{number}. {entry.title} · {entry.time_minutes} min")
            st.text(entry.objective)
            if entry.reveal_prompts:
                st.text("Questions to ask before revealing the answers")
                for question_number, prompt in enumerate(entry.reveal_prompts, start=1):
                    st.text(f"{question_number}. {prompt}")
            if entry.required_points:
                st.text("Required points to cover")
                for point in entry.required_points:
                    st.text(f"• {point}")
            evidence = snapshot.sources[index] if index < len(snapshot.sources) else None
            if evidence is not None and evidence.teaching_points:
                if evidence.blocked:
                    st.text("Evidence gaps to resolve")
                with st.expander("Teaching points and supporting passages",
                                 expanded=evidence.blocked or any(point.confirmed for point in evidence.teaching_points)):
                    for point_number, point in enumerate(evidence.teaching_points, start=1):
                        st.text(point.point)
                        if point.confirmed:
                            st.caption("Instructor confirmed this point as written.")
                        if point.blocked:
                            st.warning(point.gap)
                            show_gap_actions(manager, snapshot, number, point_number, point, busy)
                        for passage in point.passages:
                            role = "Primary source" if passage.primary else "Supplemental reference"
                            location = source_location(passage.section, passage.pages)
                            st.text(f"{role} · {passage.source}{location}\n{passage.excerpt}")
                            if passage.url:
                                st.link_button("Open source passage", passage.url)
            if evidence is not None or entry.outside_sources:
                label = RETRIEVAL_STATUS.get(evidence.state, "Source details") if evidence else "Outside source leads"
                with st.expander(label):
                    if evidence is not None:
                        for source in evidence.retrieved:
                            st.text(source.source + source_location(source.section, source.pages))
                        for source in evidence.supplemental:
                            label = "Local reference excerpt" if source.pages and not source.url else "Verified supplemental excerpt"
                            st.text(f"{label} · {source.source}" + source_location(source.section, source.pages))
                            if source.excerpt:
                                st.text(source.excerpt)
                            if source.url:
                                st.link_button("Open supplemental reference", source.url)
                        for lead in evidence.supplemental_leads:
                            st.text(f"Unverified supplemental lead · {lead}")
                        if evidence.fabricated:
                            st.text("Unverified reference IDs · " + ", ".join(evidence.fabricated))
                        if evidence.unmatched:
                            st.text("Unmatched reference IDs · " + ", ".join(evidence.unmatched))
                    if entry.outside_sources:
                        st.text("Outside source leads to check")
                        for lead in entry.outside_sources:
                            st.text(lead)
            reviewed = number in snapshot.reviewed_slides
            checked = st.checkbox(
                "Reviewed", value=reviewed, key=f"reviewed-{snapshot.id}-{snapshot.revision}-{number}",
                disabled=busy,
                help="Mark this slide reviewed after checking its teaching points and source passages.",
            )
            if checked != reviewed:
                try:
                    manager.mark_slide_reviewed(snapshot.id, snapshot.revision, number, checked)
                except (RunConflict, KeyError, ValueError) as error:
                    show_error(error)
                    return
                st.rerun()


def source_location(section: str, pages: str) -> str:
    parts = [section] if section else []
    if pages and not section.lower().startswith("slide "):
        parts.append(f"p. {pages}")
    return " · " + " · ".join(parts) if parts else ""


def show_gap_actions(manager: RunManager, snapshot, slide, point_number, point, busy) -> None:
    key = f"{snapshot.id}-{snapshot.revision}-{slide}-{point_number}"
    reviewed, passage, revision, removal = st.columns(4)
    with reviewed:
        confirmed = st.button("Correct as written", key=f"confirm-{key}", disabled=busy,
                              help="Attest to this wording using your own knowledge or guideline review. No upload is required.")
    sources = snapshot.source_options
    with passage, st.popover("Use a source passage", disabled=busy or not sources):
        if sources:
            source_index = st.selectbox(
                "Source document", range(len(sources)),
                format_func=lambda index: sources[index][0], key=f"passage-source-{key}",
            )
            name, count = sources[source_index]
            pages = st.multiselect(
                "Slides to check" if name.lower().endswith(".pptx") else "Pages to check",
                range(1, count + 1), max_selections=3, key=f"passage-pages-{key}-{source_index}",
            )
            use_passage = st.button("Check these passages", disabled=not pages, key=f"use-passage-{key}")
        else:
            use_passage = False
    with revision, st.popover("Revise and recheck", disabled=busy):
        with st.form(f"edit-point-{key}"):
            text = st.text_area("Revised wording", value=point.point, max_chars=2000)
            revise = st.form_submit_button("Check revised wording")
    with removal:
        required = len(snapshot.outline.entries[slide - 1].required_points)
        remove = st.button("Remove this point", key=f"remove-{key}", disabled=busy or point_number > required,
                           help="An optional teaching point can be removed. An objective or question can be revised.")
    args = (snapshot.id, snapshot.revision, slide, point_number)
    try:
        if confirmed:
            manager.confirm_point(*args)
        elif use_passage:
            manager.use_outline_passage(*args, source_index, tuple(pages))
        elif revise:
            if not text.strip():
                st.warning("Enter the revised wording before checking this point.")
                return
            manager.revise_outline_point(*args, text=text.strip())
        elif remove:
            manager.revise_outline_point(*args)
        else:
            return
    except (RunConflict, KeyError, ValueError, OSError) as error:
        show_error(error)
        return
    st.rerun()


def review_in_progress(snapshot) -> bool:
    return snapshot.reviewing_page is not None or snapshot.supplementing_slide is not None


def show_supplemental_lookup(manager: RunManager, snapshot, provider) -> None:
    if snapshot.status != "awaiting_approval" or snapshot.source_extractor is None or provider not in {"anthropic", "openai"}:
        return
    st.subheader("Supplemental references")
    st.caption("Eir uses the slide’s title and objective to look for supporting passages. Review any excerpts against the slide’s teaching points.")
    busy = review_in_progress(snapshot)
    with st.form(f"supplemental-{snapshot.id}-{snapshot.revision}"):
        slide = st.selectbox(
            "Slide to supplement", range(1, snapshot.total_slides + 1),
            format_func=lambda number: f"{number}. {snapshot.outline.entries[number - 1].title}",
            disabled=busy,
        )
        reference_url = st.text_input("Reference URL (optional)", max_chars=500, disabled=busy)
        requested = st.form_submit_button("Find supplemental references", disabled=busy)
    if requested:
        try:
            manager.find_references(snapshot.id, snapshot.revision, slide, reference_url)
        except (RunConflict, KeyError, ValueError) as error:
            show_error(error)
            return
        st.rerun()


def show_review(manager: RunManager, snapshot) -> None:
    if snapshot.status != "awaiting_approval":
        return
    st.subheader("Review decision")
    st.caption("Generate PowerPoint after reviewing the outline. Request revision to propose a new outline.")
    if snapshot.outline_blocked:
        count = snapshot.evidence_gap_count
        st.warning(f"Resolve {count} evidence {'gap' if count == 1 else 'gaps'} before generating.")
        for number, evidence in enumerate(snapshot.sources, start=1):
            if evidence.blocked:
                st.markdown(f"[Review slide {number}](#outline-slide-{number})")
    busy = review_in_progress(snapshot)
    with st.form(f"review-{snapshot.id}-{snapshot.revision}"):
        automatic_visuals = st.checkbox(
            "Add verified visuals", value=True, disabled=busy,
            help="Use the teaching sources first, then look for verified outside figures when they help.",
        )
        visual_selections = show_visual_candidates(snapshot, busy)
        feedback = st.text_area(
            "Revision feedback",
            placeholder="Describe what should change in the outline",
            key=f"feedback-{snapshot.id}-{snapshot.revision}",
        )
        with st.expander("Use a verified figure record"):
            image_record = st.text_input("Verified figure record (optional)",
                                         help="Path to a local JSON record for figures assigned to this outline.")
        approve, revise, discard = st.columns(3)
        with approve:
            approved = st.form_submit_button("Generate PowerPoint", type="primary", use_container_width=True,
                                              disabled=busy or snapshot.outline_blocked)
        with revise:
            revised = st.form_submit_button("Request revision", use_container_width=True,
                                            disabled=busy)
        with discard:
            discarded = st.form_submit_button("Discard run", use_container_width=True,
                                             disabled=busy)
    try:
        if approved:
            options = {}
            if not automatic_visuals:
                options["automatic_visuals"] = False
            if image_record.strip():
                options["image_record"] = image_record.strip()
            if visual_selections:
                options["visual_selections"] = visual_selections
            manager.approve(snapshot.id, snapshot.revision, **options)
        elif revised:
            if not feedback.strip():
                st.warning("Enter feedback before requesting a revision.")
                return
            manager.revise(snapshot.id, snapshot.revision, feedback.strip())
        elif discarded:
            manager.discard(snapshot.id, snapshot.revision)
        else:
            return
    except (RunConflict, KeyError, OSError, ValueError) as error:
        show_error(error)
        return
    st.rerun()


def show_visual_candidates(snapshot, busy) -> tuple[str, ...]:
    if not snapshot.visual_candidates:
        return ()
    st.subheader("Proposed visuals")
    st.caption("Review the original and choose up to one visual per slide.")
    selected = []
    for candidate in snapshot.visual_candidates:
        entry = snapshot.outline.entries[candidate.slide_number - 1]
        with st.container(border=True):
            st.text(f"Slide {candidate.slide_number} · {entry.title}")
            st.text(f"{candidate.source_name} · {candidate.source_location}")
            st.caption(candidate.reuse_status)
            if candidate.preview:
                st.image(candidate.preview, caption=candidate.description, width=420)
            for finding in candidate.findings:
                st.text(finding)
            for uncertainty in candidate.uncertainties:
                st.text(f"Uncertainty · {uncertainty}")
            if candidate.preview and st.checkbox(
                "Include this visual. I have confirmed permission to reuse it.",
                key=f"visual-{snapshot.id}-{snapshot.revision}-{candidate.id}", disabled=busy,
            ):
                selected.append(candidate.id)
    return tuple(selected)


def show_outline_pages(manager, snapshot):
    if not snapshot.source_pages or snapshot.source_extractor == "pptx" or not any(
        source.teaching_points for source in snapshot.sources
    ):
        return
    with st.expander("Add pages from the selected PDF"):
        with st.form(f"add-outline-pages-{snapshot.id}-{snapshot.revision}"):
            busy = review_in_progress(snapshot)
            slide = st.selectbox("Slide to check", range(1, snapshot.total_slides + 1), disabled=busy)
            pages = st.multiselect("Additional PDF pages", range(1, snapshot.source_pages + 1),
                                   max_selections=3, disabled=busy)
            add = st.form_submit_button("Check the selected pages", disabled=busy)
        if add:
            try:
                manager.add_outline_pages(snapshot.id, snapshot.revision, slide, pages)
            except (RunConflict, ValueError) as error:
                show_error(error)
                return
            st.rerun()


def show_visual_review(manager: RunManager, snapshot, visual_config) -> None:
    if snapshot.source_extractor in (None, "pptx") or snapshot.source_pages < 1:
        return
    st.subheader("Optional page check")
    st.caption("An AI checks one original PDF page at a time. Its notes are unreviewed and do not replace the extracted text.")
    checked_pages = {review.page_number for review in snapshot.visual_reviews}
    st.progress(
        min(len(checked_pages) / snapshot.source_pages, 1.0),
        text=f"Original PDF pages checked: {len(checked_pages)} of {snapshot.source_pages}",
    )
    if snapshot.reviewing_page is not None:
        st.info(f"Checking original PDF page {snapshot.reviewing_page}.")
    if snapshot.visual_message:
        st.text(snapshot.visual_message)
    for review in sorted(snapshot.visual_reviews, key=lambda item: item.page_number):
        with st.container(border=True):
            st.text(f"Original PDF page {review.page_number} · Unreviewed AI notes")
            for note in review.missing:
                st.text(f"Possible missing content: {note}")
            for note in review.uncertainties:
                st.text(f"Uncertainty: {note}")
            if not review.missing and not review.uncertainties:
                st.text("No missing content or uncertainty reported by the page check.")
    if snapshot.status != "awaiting_approval":
        return
    if visual_config is None:
        st.info("To enable page checks, set visual.provider and visual.model in config.local.yaml, then restart Streamlit.")
    else:
        st.caption(f"Page check provider: {visual_config['provider']} / {visual_config['model']} · Separate from outline and slide generation.")
        if visual_config["provider"] == "anthropic":
            st.caption("Anthropic receives the rendered page image and extracted page text.")
        elif visual_config["provider"] == "openai":
            st.caption("OpenAI receives the rendered page image and extracted page text.")
        elif visual_config["provider"] == "ollama":
            st.caption("Ollama processes the page image and extracted page text locally.")
    disabled = visual_config is None or review_in_progress(snapshot)
    with st.form(f"page-check-{snapshot.id}-{snapshot.revision}"):
        page_number = st.number_input(
            "Original PDF page number", min_value=1, max_value=snapshot.source_pages,
            value=1, step=1, disabled=disabled,
        )
        requested = st.form_submit_button(
            "Check this page", disabled=disabled,
        )
    if requested:
        try:
            manager.review_page(snapshot.id, snapshot.revision, int(page_number))
        except (RunConflict, ValueError, OSError) as error:
            show_error(error)
            return
        st.rerun()


def show_slide_repair(manager: RunManager, snapshot, provider) -> None:
    if snapshot.status not in {"completed", "repairing"} or snapshot.artifacts is None:
        return
    if snapshot.repair_message:
        st.text(snapshot.repair_message)
    if snapshot.repair_findings:
        st.markdown("**Repair review findings**")
        for finding in snapshot.repair_findings:
            st.text(finding)
    if snapshot.status == "repairing" or not snapshot.repair_targets or not snapshot.repair_available:
        return

    flagged_slides = snapshot.repair_targets
    selected_source = snapshot.source_extractor is not None
    source_is_presentation = snapshot.source_extractor == "pptx"

    def slide_label(number):
        if snapshot.outline is None:
            return f"Slide {number}"
        return f"{number}. {snapshot.outline.entries[number - 1].title}"

    with st.form(f"slide-repair-{snapshot.id}-{snapshot.revision}"):
        slide = st.selectbox("Flagged slide to repair", flagged_slides, format_func=slide_label)
        feedback = st.text_area(
            "Correction feedback (optional)",
            placeholder="Describe what should change or what evidence to check",
        )
        revised_title = st.text_input("Revised slide title (optional)", max_chars=160,
                                      help="The existing learning objective and timing still apply.")
        notes_only = st.checkbox("Edit speaker notes only", help="Keep the current title and bullets.")
        page_numbers = ()
        if selected_source and snapshot.source_pages and snapshot.repair_pages_available:
            page_numbers = tuple(st.multiselect(
                "Additional source slides (optional)" if source_is_presentation else "Additional CPG PDF pages (optional)",
                range(1, snapshot.source_pages + 1),
                max_selections=3,
                help="Select up to three source locations to include in the repair.",
            ))
        reference_url = ""
        if selected_source and provider == "anthropic":
            reference_url = st.text_input(
                "Public reference URL (optional)",
                max_chars=500,
                help="Anthropic can look up supporting evidence from this URL.",
            )
        requested = st.form_submit_button("Fix and re-review", type="primary")
    if requested:
        try:
            title_change = {"revised_title": revised_title.strip()} if revised_title.strip() else {}
            repair_options = {**title_change, **({"notes_only": True} if notes_only else {})}
            manager.repair_slide(
                snapshot.id, snapshot.revision, slide, feedback.strip(),
                page_numbers=page_numbers, reference_url=reference_url, **repair_options,
            )
        except (RunConflict, KeyError, ValueError, OSError) as error:
            show_error(error)
            return
        st.rerun()


def show_deck_rereview_action(manager: RunManager, bundle_id: str, *, key: str, disabled: bool) -> None:
    if st.button("Full-deck re-review", key=key, disabled=disabled):
        try:
            st.session_state.selected_run_id = manager.review_deck(bundle_id)
        except (RunConflict, KeyError, ValueError, OSError) as error:
            show_error(error)
            return
        st.rerun()


def show_deck_rereview_findings(verdicts) -> None:
    if not verdicts:
        return
    passed = sum(verdict.passed for verdict in verdicts)
    st.subheader("Full-deck re-review findings")
    st.text(f"{passed} of {len(verdicts)} slides passed · {len(verdicts) - passed} flagged")
    for number, verdict in enumerate(verdicts, 1):
        if not verdict.passed:
            st.text(f"Slide {number} · Flagged")
            for problem in verdict.problems:
                st.text(problem)


def show_run(manager: RunManager, run_id: str, visual_config, provider) -> str | None:
    try:
        snapshot = manager.snapshot(run_id)
    except KeyError:
        st.session_state.pop("selected_run_id", None)
        st.warning("This run is no longer available.")
        return None

    st.subheader("Current run")
    st.text(f"{snapshot.spec.topic} · {snapshot.spec.duration_minutes} min · {snapshot.spec.audience}")
    status_label = "Re-reviewing" if snapshot.status == "rereviewing" else snapshot.status.replace("_", " ").title()
    st.text(f"Status: {status_label}")
    st.text(f"Source: {snapshot.source_name or 'Indexed documents'}")
    if snapshot.reference_names:
        st.text("Supporting references · " + ", ".join(snapshot.reference_names))
    if snapshot.source_extractor is not None:
        st.text(f"Text extractor: {snapshot.source_extractor}")
    for warning in snapshot.source_warnings:
        st.warning(warning)
    if snapshot.message:
        st.text(snapshot.message)
    if snapshot.status in {"generating", "rereviewing"} and snapshot.total_slides:
        progress_label = "Slides re-reviewed" if snapshot.status == "rereviewing" else "Slides completed"
        st.progress(
            min(snapshot.completed_slides / snapshot.total_slides, 1.0),
            text=f"{progress_label}: {snapshot.completed_slides} of {snapshot.total_slides}",
        )
    if snapshot.status == "awaiting_approval":
        show_outline(manager, snapshot)
        show_supplemental_lookup(manager, snapshot, provider)
        show_outline_pages(manager, snapshot)
    show_visual_review(manager, snapshot, visual_config)
    if snapshot.status == "awaiting_approval":
        show_review(manager, snapshot)
    if snapshot.review_verdicts:
        show_deck_rereview_findings(snapshot.review_verdicts)
    else:
        show_flags(snapshot.flags)
    if snapshot.lesson_review is not None:
        st.subheader("Whole-lesson review")
        if snapshot.lesson_review.status == "passed":
            st.text("Lesson review passed.")
        elif snapshot.lesson_review.status == "unavailable":
            st.warning(snapshot.lesson_review.error or "The lesson review could not finish.")
        else:
            for issue in snapshot.lesson_review.issues:
                location = f"Slide {issue.slide_number}" if issue.slide_number is not None else "Whole lesson"
                st.text(f"{location} · {issue.message}")
    show_slide_repair(manager, snapshot, provider)
    bundle_id = None
    if snapshot.artifacts is not None:
        show_artifacts(snapshot.artifacts, key_prefix=snapshot.id)
        if snapshot.status == "completed" and snapshot.rereview_available:
            bundle_id = snapshot.artifacts.deck.parent.name
            show_deck_rereview_action(
                manager, bundle_id, key=f"rereview-current-{snapshot.id}",
                disabled=manager.active_id() is not None,
            )
    if snapshot.status in {"failed", "discarded"}:
        st.info("This run is closed. You can start another request.")
    return bundle_id


def request_form(manager: RunManager, *, disabled: bool, source_folder: str) -> None:
    st.subheader("New training request")
    folder = Path(source_folder).expanduser()
    if not folder.is_absolute():
        folder = OUTPUT_ROOT.parent / folder
    source_error = None
    try:
        source_paths = list_source_files(folder)
    except (OSError, ValueError) as error:
        source_paths = ()
        source_error = str(error)
    try:
        saved_sources = {run.id: run.title for run in manager.history() if run.rereview_available}
    except OSError:
        saved_sources = {}
    source_form = st.session_state.get("source_form", 0)
    with st.form("new-request", clear_on_submit=False):
        topic = st.text_input("Topic", placeholder="e.g. Blunt abdominal trauma assessment", disabled=disabled)
        audience = st.text_input("Audience", placeholder="e.g. Combat medics", disabled=disabled)
        duration = st.number_input(
            "Duration in minutes", min_value=2, value=30, step=1, disabled=disabled
        )
        teaching_instructions = st.text_area(
            "Teaching instructions (optional)", disabled=disabled,
            placeholder="e.g. On the final practice slide, ask two questions before revealing the answers.",
            help="Request question-first slides anywhere in the lesson. Check the proposed questions before approving.",
        )
        st.markdown("**Primary source**")
        st.caption("Upload one PDF or PowerPoint, or select one from the library. With no source selected, Eir searches indexed documents.")
        primary_upload = st.file_uploader(
            "Upload primary source", type=["pdf", "pptx"], max_upload_size=MAX_SOURCE_BYTES // (1024 * 1024),
            disabled=disabled, key=f"primary-upload-{source_form}",
        )
        library_source = st.selectbox(
            "Primary source from library", source_paths, format_func=lambda path: path.name,
            index=None, disabled=disabled or not source_paths, key=f"primary-library-{source_form}",
        )
        st.markdown("**Supporting references (optional)**")
        uploaded_references = st.file_uploader(
            "Upload supporting references", type=["pdf", "pptx"], accept_multiple_files=True,
            max_upload_size=MAX_SOURCE_BYTES // (1024 * 1024), disabled=disabled, key=f"references-upload-{source_form}",
        )
        library_references = st.multiselect(
            "Supporting references from library", source_paths, format_func=lambda path: path.name,
            disabled=disabled or not source_paths, key=f"references-library-{source_form}",
        )
        reference_bundle_id = None
        if saved_sources:
            reference_bundle_id = st.selectbox(
                "Reuse verified outside references (optional)", tuple(saved_sources),
                format_func=lambda run_id: f"{saved_sources[run_id]} · {run_id}",
                index=None, disabled=disabled, key=f"references-saved-{source_form}",
                help="Reuse verified excerpts from a saved run with the same primary source.",
            )
        submitted = st.form_submit_button("Create outline", type="primary", disabled=disabled)
    if source_error:
        st.warning(f"Source library is unavailable. {source_error}. You can upload material or use indexed documents.")
    elif not source_paths:
        st.info("The source library has no PDF or PowerPoint files. You can upload material or use indexed documents.")
    if not submitted:
        return
    if not topic.strip() or not audience.strip():
        st.warning("Enter a topic and audience.")
        return
    if primary_upload is not None and library_source is not None:
        st.warning("Use one primary source. Clear the library selection or remove the upload.")
        return
    if primary_upload is None and library_source is None and (
        uploaded_references or library_references or reference_bundle_id
    ):
        st.warning("Choose a primary source before adding supporting references.")
        return
    try:
        spec = RequestSpec(
            topic=topic.strip(), audience=audience.strip(), duration_minutes=int(duration),
            teaching_instructions=teaching_instructions.strip(),
        )
        if primary_upload is not None or library_source is not None:
            selected_source = (
                UploadedSource(primary_upload.name, primary_upload.getvalue())
                if primary_upload is not None else library_source
            )
            reference_paths = (
                *library_references,
                *(UploadedSource(upload.name, upload.getvalue()) for upload in uploaded_references),
            )
            st.session_state.selected_run_id = manager.start(
                spec, source_path=selected_source, source_extractor="auto",
                reference_bundle_id=reference_bundle_id,
                reference_paths=reference_paths,
            )
        else:
            st.session_state.selected_run_id = manager.start(spec)
    except (RunConflict, ValueError, OSError) as error:
        show_error(error)
        return
    st.session_state.source_form = source_form + 1
    st.rerun()


def history_panel(manager: RunManager, current_rereview_bundle: str | None, *, disabled: bool) -> None:
    with st.expander("Completed run history", expanded=False):
        try:
            history = manager.history()
        except OSError as error:
            show_error(error)
            return
        if not history:
            st.text("No completed runs yet.")
            return
        options = {run.id: run for run in history}

        def run_label(run_id):
            run = options[run_id]
            return " · ".join(filter(None, (run.title, SOURCE_LABELS.get(run.source_mode), run.created_at)))

        chosen = st.selectbox(
            "Select a run",
            options=list(options),
            format_func=run_label,
        )
        run = options[chosen]
        show_flags(run.flags)
        show_artifacts(run.artifacts, key_prefix=f"history-{chosen}")
        if run.rereview_available and chosen != current_rereview_bundle:
            show_deck_rereview_action(manager, chosen, key=f"rereview-history-{chosen}", disabled=disabled)
        elif not run.rereview_available and run.source_mode == "selected_pdf":
            st.caption("Full-deck re-review requires the saved slide and evidence snapshots for this run.")


st.title("Eir training review")
st.caption("Local, single-operator preview · Generated material requires subject matter review before teaching.")

try:
    from src.llm import config

    st.text(f"Configured model · {config['provider']} / {config['model']}")
except (OSError, ValueError) as error:
    show_error(error)
    st.stop()

manager = run_manager()
active_id = manager.active_id()
request_form(manager, disabled=active_id is not None, source_folder=config["source_folder"])
if active_id is not None:
    st.session_state.selected_run_id = active_id

selected_id = st.session_state.get("selected_run_id")
current_rereview_bundle = None
if selected_id:
    # Only the run panel refreshes while a worker is active.
    if active_id == selected_id:
        @st.fragment(run_every="2s")
        def live_run_panel() -> None:
            show_run(manager, selected_id, config.get("visual"), config["provider"])
            if manager.active_id() != selected_id:
                st.rerun()

        live_run_panel()
    else:
        current_rereview_bundle = show_run(manager, selected_id, config.get("visual"), config["provider"])

history_panel(manager, current_rereview_bundle, disabled=active_id is not None)
