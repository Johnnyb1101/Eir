from hashlib import sha256
import json
from pathlib import Path
import sys
from time import monotonic, sleep
from types import ModuleType, SimpleNamespace

import pytest

from src import ui_jobs
from src.agents import critic, deck_review, outliner, writer
from src.contracts import Outline, OutlineEntry, RequestSpec, Slide, SlideGrade
from src.llm import record_usage
from src.pipeline import PreparedOutline
from src.source_pdf import SelectedPdf, SourcePage
from src.ui_jobs import RunConflict, RunManager


def await_status(manager, run_id, status):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        result = manager.snapshot(run_id)
        if result.status in {status, "failed"}:
            assert result.status == status, result.message
            return result
        sleep(0.01)
    pytest.fail(f"Expected {status}, found {manager.snapshot(run_id).status}")


@pytest.fixture
def example_pipeline(monkeypatch):
    retriever = ModuleType("src.retrieve")
    source = {"id": "source-s0", "source": "Training guideline", "section": "Assessment",
              "pages": "2-3", "text": "Example content"}
    retriever.retrieve = lambda _: [source]
    retriever.document_sections = lambda chunks: chunks
    retriever.entry_query = lambda entry: entry.objective
    monkeypatch.setitem(sys.modules, "src.retrieve", retriever)

    def outline(spec, chunks, feedback):
        title = "Updated assessment" if feedback else "Initial assessment"
        record_usage({"agent": "outliner", "input_tokens": 3})
        return Outline(topic=spec.topic, entries=[OutlineEntry(
            title=title, objective="Describe the assessment", time_minutes=2, chunk_ids=[source["id"]],
        )])

    def write(entry, chunks, feedback=None, **_):
        record_usage({"agent": "writer", "input_tokens": 5})
        return Slide(title=entry.title, bullets=["Assessment cue"], speaker_notes="Example notes",
                     time_minutes=2, citations=[chunks[0]["id"]])

    monkeypatch.setattr(outliner, "outline_deck", outline)
    monkeypatch.setattr(writer, "write_slide", write)
    monkeypatch.setattr(critic, "critique_slide", lambda *_, **__: SlideGrade(
        passed=False, problems=["Assessment objective needs review"],
    ))
    monkeypatch.setattr(deck_review, "review_lesson", lambda _deck, _outline, *, audience, **_options:
                        deck_review.LessonReview("passed" if audience else "unavailable", ()))


@pytest.fixture
def manager(tmp_path):
    instance = RunManager(tmp_path)
    yield instance
    instance._executor.shutdown(wait=True)


def test_review_revision_progress_and_saved_run(manager, example_pipeline):
    spec = RequestSpec(topic="Trauma training", audience="Medics", duration_minutes=2)
    run_id = manager.start(spec)
    first = await_status(manager, run_id, "awaiting_approval")
    assert first.sources[0].retrieved[0].source == "Training guideline"
    assert first.artifacts is None
    with pytest.raises(RunConflict):
        manager.start(spec)

    manager.revise(run_id, first.revision, "Focus on assessment")
    second = await_status(manager, run_id, "awaiting_approval")
    assert second.outline.entries[0].title == "Updated assessment"
    with pytest.raises(RunConflict):
        manager.approve(run_id, first.revision)
    manager.approve(run_id, second.revision)
    with pytest.raises(RunConflict):
        manager.approve(run_id, second.revision)

    result = await_status(manager, run_id, "completed")
    assert result.completed_slides == result.total_slides == 1
    assert result.flags[0].slide_index == 0
    assert result.artifacts.deck.read_bytes().startswith(b"PK")
    packet = result.artifacts.packet.read_text(encoding="utf-8")
    assert "NEEDS REVIEW" in packet
    assert "## Whole-lesson review\n**Status:** PASSED" in packet
    assert "Training guideline, Assessment, 2-3" in packet
    events = json.loads(result.artifacts.log.read_text(encoding="utf-8"))
    assert [event.get("action") for event in events if event["agent"] == "human"] == [
        "run_requested", "outline_rejected", "outline_approved",
    ]
    assert sum(event["agent"] == "writer" for event in events) == 3
    assert manager.active_id() is None
    assert manager.history()[0].flags == result.flags


def test_approved_figure_is_in_initial_export_and_survives_notes_repair(manager, example_pipeline,
                                                                      monkeypatch, tmp_path):
    from PIL import Image

    from src.reexport import figure_credits, validate_exported_figures

    spec = RequestSpec(topic="Diagram practice", audience="New staff", duration_minutes=2)
    run_id = manager.start(spec)
    outline = await_status(manager, run_id, "awaiting_approval")
    image = tmp_path / "diagram.png"
    Image.new("RGB", (60, 50), "teal").save(image)
    filename = tmp_path / "figure.json"
    record = {"slide_number": 1, "slide_title": "Wrong title", "filename": image.name,
              "sha256": sha256(image.read_bytes()).hexdigest(), "alt_text": "Practice diagram",
              "credit": "Test diagram · CC BY 4.0", "source_url": "https://example.com/diagram",
              "license_url": "https://creativecommons.org/licenses/by/4.0/", "changes": "None.",
              "key": {"1": "First item", "2": "Second item"}, "visible_numbers": [1, 2]}
    filename.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="approved slide title"):
        manager.approve(run_id, outline.revision, image_record=filename)
    record["slide_title"] = outline.outline.entries[0].title
    filename.write_text(json.dumps(record), encoding="utf-8")
    manager.approve(run_id, outline.revision, image_record=filename)
    initial = await_status(manager, run_id, "completed")
    image.unlink()

    monkeypatch.setattr(critic, "critique_slide", lambda *_, **__: SlideGrade(passed=True))
    manager.repair_slide(run_id, initial.revision, 1, "Clarify the notes", notes_only=True)
    repaired = await_status(manager, run_id, "completed")
    assert repaired.artifacts.deck != initial.artifacts.deck
    assert not repaired.flags
    for artifacts in (initial.artifacts, repaired.artifacts):
        audit = json.loads(artifacts.log.read_text(encoding="utf-8"))
        credits = figure_credits(audit, sha256(artifacts.deck.read_bytes()).hexdigest())
        assert len(credits) == 1 and credits[0]["key"] == record["key"]
        validate_exported_figures(artifacts.deck, credits)
        assert record["credit"] in artifacts.packet.read_text(encoding="utf-8")


def test_selected_pdf_run_combines_local_and_saved_evidence_across_revisions(manager, tmp_path, monkeypatch):
    filenames = ("guideline.pdf", "medic-protocol.pdf", "training-reference.pdf")
    documents = {
        name: SelectedPdf(name, name, digit * 64,
                          (SourcePage("page-s1", 1, "Assessment", f"{name} text", f"{name} text"),),
                          (), "pdfium", 1, b"")
        for name, digit in zip(filenames, "abc", strict=True)
    }
    primary = documents[filenames[0]]
    saved_chunk = {"id": "saved-reference", "source": "Publisher", "section": "Assessment",
                   "pages": "", "text": "Verified excerpt", "kind": "supplemental", "url": "https://example.com"}
    calls = []
    rechecks = []

    def read_pdf(path, *, extractor):
        assert extractor == "pdfium"
        return documents[path.name]

    def prepare(spec, feedback, *, selected_source, supplemental):
        assert selected_source is primary
        calls.append((feedback, supplemental))
        outline = Outline(topic=spec.topic, entries=[
            OutlineEntry(title="Assessment", objective="Describe the assessment", time_minutes=2),
        ])
        return PreparedOutline(outline, (), ([],), evidence_checked=True)

    def recheck(prepared, index, additions):
        rechecks.append((index, additions))
        return prepared

    monkeypatch.setattr(ui_jobs, "read_selected_pdf", read_pdf)
    monkeypatch.setattr(ui_jobs, "prepare_outline", prepare)
    monkeypatch.setattr(ui_jobs, "recheck_entry", recheck)
    monkeypatch.setattr(manager, "_load_bundle", lambda _: (
        None, SimpleNamespace(source=primary, chunks=((saved_chunk,),)),
    ))
    spec = RequestSpec(topic="Trauma training", audience="Medics", duration_minutes=2)
    run_id = manager.start(
        spec, source_path=tmp_path / filenames[0], source_extractor="pdfium",
        reference_paths=tuple(tmp_path / name for name in filenames[1:]), reference_bundle_id="saved-run",
    )
    first = await_status(manager, run_id, "awaiting_approval")
    assert first.reference_names == filenames[1:]
    feedback = "Focus on the initial assessment"
    manager.revise(run_id, first.revision, feedback)
    revised = await_status(manager, run_id, "awaiting_approval")
    (_, evidence), (revision_feedback, revised_evidence) = calls
    assert revision_feedback == feedback and revised_evidence == evidence
    assert evidence[0] == saved_chunk
    assert [chunk["source"] for chunk in evidence[1:]] == list(filenames[1:])
    assert {chunk["document_sha256"] for chunk in evidence[1:]} == {"b" * 64, "c" * 64}
    assert len({chunk["id"] for chunk in evidence}) == 3
    assert all(chunk["kind"] == "supplemental" for chunk in evidence)
    manager.add_outline_pages(run_id, revised.revision, 1, (1,))
    manager._executor.submit(lambda: None).result(timeout=5)
    assert rechecks == [(0, (primary.as_evidence(primary.pages[0]), *evidence))]


def test_failed_render_stays_out_of_history(manager, example_pipeline, monkeypatch, tmp_path):
    def broken_render(*_):
        raise OSError("example render error")

    monkeypatch.setattr("src.render.render_deck", broken_render)
    run_id = manager.start(RequestSpec(topic="Training", audience="Medics", duration_minutes=2))
    outline = await_status(manager, run_id, "awaiting_approval")
    manager.approve(run_id, outline.revision)
    result = await_status(manager, run_id, "failed")
    assert "exporting" in result.message
    assert "example render error" not in result.message
    assert result.artifacts is None
    assert not manager.history()
    assert manager.active_id() is None
    partial = tmp_path / "runs" / run_id / "partial-usage.json"
    assert json.loads(partial.read_text(encoding="utf-8"))[-1]["action"] == "run_failed"


def test_history_keeps_multiple_benchmarks_within_one_folder(manager, tmp_path):
    benchmark = tmp_path / "benchmark-example"
    benchmark.mkdir()
    for stamp in ("first", "second", "partial"):
        (benchmark / f"deck_{stamp}.pptx").touch()
        (benchmark / f"review_packet_{stamp}.md").write_text(f"# Review Packet: {stamp}", encoding="utf-8")
        if stamp != "partial":
            (benchmark / f"run_{stamp}.json").write_text("[]", encoding="utf-8")
    history = manager.history()
    assert {run.title for run in history} == {"first", "second"}
    assert len({run.id for run in history}) == 2


def test_cli_uses_shared_pipeline_and_existing_output_paths(example_pipeline, monkeypatch, tmp_path, capsys):
    import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / "output").mkdir()
    (tmp_path / "logs").mkdir()
    answers = iter(["Create training", "n", "Focus on assessment", "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(main, "parse_request", lambda _: RequestSpec(
        topic="Training", audience="Medics", duration_minutes=2,
    ))
    main.main()

    assert (tmp_path / "output" / "deck.pptx").read_bytes().startswith(b"PK")
    (packet,) = (tmp_path / "output").glob("review_packet_*.md")
    (log,) = (tmp_path / "logs").glob("run_*.json")
    assert packet.stem.removeprefix("review_packet_") == log.stem.removeprefix("run_")
    assert "Updated assessment" in packet.read_text(encoding="utf-8")
    output = capsys.readouterr().out
    assert "FLAGGED FOR HUMAN REVIEW" in output
    assert "Whole-lesson review: passed" in output


def test_streamlit_approval_flow(manager, example_pipeline, monkeypatch):
    streamlit = pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    streamlit.cache_resource.clear()
    monkeypatch.setattr("src.ui_jobs.RunManager", lambda _, **_options: manager)
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=10)
    try:
        app.run()
        assert not app.exception
        app.text_input[0].set_value("Test training")
        app.text_input[1].set_value("Medics")
        app.number_input[0].set_value(2)
        next(button for button in app.button if button.label == "Create outline").click().run()
        run_id = manager.active_id()
        assert run_id is not None
        await_status(manager, run_id, "awaiting_approval")
        app.run()
        assert not app.exception
        next(button for button in app.button if button.label == "Generate PowerPoint").click().run()
        await_status(manager, run_id, "completed")
        app.run()
        assert not app.exception
        assert {button.label for button in app.get("download_button")} == {
            "PowerPoint deck", "Review packet", "Audit log",
        }
    finally:
        streamlit.cache_resource.clear()


def test_streamlit_teaching_instructions_show_questions_and_packet_answers(manager, example_pipeline, monkeypatch):
    streamlit = pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    instructions = "Ask two questions on the practice slide before revealing the answers."
    prompts = ["What do you assess first?", "What information do you record?"]
    answers = ["Check the scene for hazards.", "Record the time of the assessment."]

    def outline(spec, chunks, feedback):
        assert spec.teaching_instructions == instructions
        return Outline(topic=spec.topic, entries=[
            OutlineEntry(title="Introduction", objective="Introduce the assessment", time_minutes=2,
                         chunk_ids=[chunks[0]["id"]]),
            OutlineEntry(title="Practice", objective="Practice the assessment", time_minutes=2,
                         chunk_ids=[chunks[0]["id"]], reveal_prompts=prompts),
        ])

    def write(entry, chunks, feedback=None, **_):
        return Slide(title=entry.title, bullets=answers if entry.reveal_prompts else ["Assessment overview"],
                     speaker_notes="Pause for discussion.", time_minutes=entry.time_minutes,
                     citations=[chunks[0]["id"]], reveal_prompts=entry.reveal_prompts)

    streamlit.cache_resource.clear()
    monkeypatch.setattr("src.ui_jobs.RunManager", lambda _, **_options: manager)
    monkeypatch.setattr(outliner, "outline_deck", outline)
    monkeypatch.setattr(writer, "write_slide", write)
    monkeypatch.setattr(critic, "critique_slide", lambda *_, **__: SlideGrade(passed=True))
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=10)
    try:
        app.run()
        app.text_input[0].set_value("Assessment training")
        app.text_input[1].set_value("New team members")
        app.number_input[0].set_value(4)
        next(area for area in app.text_area if area.label == "Teaching instructions (optional)").set_value(instructions)
        next(button for button in app.button if button.label == "Create outline").click().run()
        run_id = manager.active_id()
        await_status(manager, run_id, "awaiting_approval")
        app.run()
        assert not app.exception
        assert {f"{index}. {prompt}" for index, prompt in enumerate(prompts, start=1)} <= {
            element.value for element in app.text
        }

        next(button for button in app.button if button.label == "Generate PowerPoint").click().run()
        result = await_status(manager, run_id, "completed")
        packet = result.artifacts.packet.read_text(encoding="utf-8")
        assert "## Slide 1: Introduction\n**Content:**\n- Assessment overview" in packet
        practice = packet.split("## Slide 2: Practice", 1)[1]
        assert f"1. {prompts[0]}\n   - **Answer:** {answers[0]}\n" in practice
        assert f"2. {prompts[1]}\n   - **Answer:** {answers[1]}\n" in practice
        assert "Pause for discussion." in practice
        assert "Training guideline, Assessment, 2-3" in practice
        events = json.loads(result.artifacts.log.read_text(encoding="utf-8"))
        request = next(event["request"] for event in events if event.get("action") == "run_requested")
        assert request["teaching_instructions"] == instructions
    finally:
        streamlit.cache_resource.clear()
