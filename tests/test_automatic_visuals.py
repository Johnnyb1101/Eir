import json
from pathlib import Path
from unittest.mock import Mock

from src import automatic_visuals as visuals, ui_jobs
from src.contracts import Deck, Outline, OutlineEntry, RequestSpec, Slide
from src.reexport import validate_exported_figures
from src.render import render_deck
from src.review_context import validate_exported_presentation
from src.visual_catalog import reference_images


def _lesson():
    slides = [
        Slide(title=title, bullets=[bullet], speaker_notes="Instructor cue", time_minutes=2,
              citations=["guideline"], reveal_prompts=prompts)
        for title, bullet, prompts in (
            ("Mask ventilation", "Identify the mask and bag.", []),
            ("Quick check", "Bag valve mask", ["What device do you see?"]),
            ("Oral airway", "Identify the OPA.", []),
            ("Ventilation practice", "Identify the bag valve mask.", []),
        )
    ]
    entries = [
        OutlineEntry(title=slide.title, objective=slide.bullets[0], time_minutes=slide.time_minutes,
                     reveal_prompts=slide.reveal_prompts)
        for slide in slides
    ]
    return Deck(title="Airway", slides=slides), Outline(topic="Airway", entries=entries)


def _plan(*choices):
    return visuals.VisualPlan(choices=[
        visuals.VisualChoice(slide_number=number, candidate_ids=ids, query=query)
        for number, ids, query in choices
    ])


def test_source_priority_visible_export_and_no_search_for_a_reveal(monkeypatch, tmp_path):
    deck, outline = _lesson()
    fallback, source = reference_images()[1:3]
    external = Mock(side_effect=AssertionError("A source match makes this search unnecessary."))
    monkeypatch.setitem(visuals.config, "visual", {"provider": "openai"})
    monkeypatch.setattr(visuals, "source_images", lambda _: (source,))
    monkeypatch.setattr(visuals, "reference_images", lambda: (fallback,))
    monkeypatch.setattr(visuals, "search_images", external)

    def plan(prompt, *_args, **_options):
        assert [row["number"] for row in json.loads(prompt)["slides"]] == [1, 4]
        return _plan((1, [1, 0], "bag valve mask"), (2, [0], "bag valve mask"), (3, [1], ""), (4, [0], ""))

    monkeypatch.setattr(visuals, "generate", plan)
    monkeypatch.setattr(visuals, "generate_visual",
                        lambda *_args, **_options: (visuals.VisualCheck(useful=True, alt_text="Bag and mask"), {}))
    result = visuals.find_automatic_visuals(deck, outline, [object()], audience="Medics", occupied=(3,))
    assert len(result.figures) == 1
    placement, credit = result.figures[0]
    assert placement.path == source.data
    assert credit["automatic"] is True
    assert result.notes[0].startswith("Slide 4")
    external.assert_not_called()
    saved = tmp_path / "deck.pptx"
    render_deck(deck, saved, images=(placement,))
    validate_exported_figures(saved, (credit,))
    validate_exported_presentation(deck, saved)


def test_only_public_vocabulary_reaches_search_and_network_error_is_optional(monkeypatch):
    deck, outline = _lesson()
    external = Mock(side_effect=OSError("unreachable"))
    monkeypatch.setitem(visuals.config, "visual", {"provider": "openai"})
    monkeypatch.setattr(visuals, "search_images", external)
    monkeypatch.setattr(visuals, "generate", lambda *_a, **_k:
                        _plan((1, [], "private name and case 123"), (3, [], "oropharyngeal airway")))
    result = visuals.find_automatic_visuals(deck, outline, (), audience="Medics")
    assert not result.figures
    assert len(result.notes) == 2
    external.assert_called_once_with("oropharyngeal airway")


def test_missing_visual_provider_skips_planning_and_search(monkeypatch):
    deck, outline = _lesson()
    planner, external = Mock(), Mock()
    monkeypatch.setitem(visuals.config, "visual", None)
    monkeypatch.setattr(visuals, "generate", planner)
    monkeypatch.setattr(visuals, "search_images", external)
    result = visuals.find_automatic_visuals(deck, outline, (), audience="Medics")
    assert result.notes == ("Automatic visuals require a configured visual model.",)
    planner.assert_not_called()
    external.assert_not_called()


def test_local_ui_defaults_to_automatic_visuals_and_honors_opt_out(monkeypatch):
    import streamlit
    from streamlit.testing.v1 import AppTest

    _, outline = _lesson()
    snapshot = ui_jobs.RunSnapshot(
        "automatic-run", RequestSpec(topic="Airway", duration_minutes=8, audience="Medics"),
        status="awaiting_approval", outline=outline, total_slides=4,
    )
    manager = Mock()
    manager.active_id.return_value = snapshot.id
    manager.history.return_value = ()
    manager.snapshot.return_value = snapshot

    def create_manager(_root, *, automatic_visuals):
        assert automatic_visuals is True
        return manager

    monkeypatch.setattr(ui_jobs, "RunManager", create_manager)
    streamlit.cache_resource.clear()
    try:
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py")).run()
        checkbox = next(item for item in app.checkbox if item.label == "Add verified visuals")
        assert checkbox.value is True
        checkbox.uncheck()
        next(item for item in app.button if item.label == "Generate PowerPoint").click().run()
        assert not app.exception
        manager.approve.assert_called_once_with(snapshot.id, snapshot.revision, automatic_visuals=False)
    finally:
        streamlit.cache_resource.clear()
