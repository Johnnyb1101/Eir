import json

from src.agents import deck_review
from src.contracts import Deck, Outline, OutlineEntry, Slide
from src.llm import IncompleteReply


def _lesson():
    entries = [OutlineEntry(title=f"Slide {n}", objective=f"Teach point {n}",
                            required_points=[f"Point {n}"], time_minutes=2)
               for n in (1, 2)]
    slides = [Slide(title=entry.title, bullets=[f"Point {n}"],
                    speaker_notes=f"Explain point {n}.", time_minutes=2,
                    citations=["source"])
              for n, entry in enumerate(entries, 1)]
    return Deck(title="Lesson", slides=slides), Outline(topic="Lesson", entries=entries)


def _assessment():
    return deck_review._Assessment.model_validate({
        "opening": {"status": "satisfactory", "slide_number": 1, "explanation": ""},
        "closing": {"status": "satisfactory", "slide_number": 2, "explanation": ""},
        "coherence": {"status": "satisfactory", "slide_number": None, "explanation": ""},
        "repetition": {"status": "satisfactory", "slide_number": None, "explanation": ""},
        "objective_coverage": [
            {"slide_number": n, "status": "covered", "explanation": ""} for n in (1, 2)
        ],
    })


def test_review_lesson_uses_one_structured_call_and_only_lesson_content(monkeypatch):
    deck, outline = _lesson()
    calls = []

    def generate(prompt, schema, **kwargs):
        calls.append((json.loads(prompt), schema, kwargs))
        return _assessment()

    monkeypatch.setattr(deck_review, "generate", generate)
    result = deck_review.review_lesson(deck, outline)

    assert result == deck_review.LessonReview("passed")
    assert len(calls) == 1
    payload, schema, kwargs = calls[0]
    assert schema is deck_review._Assessment
    assert kwargs["structured"] is True and kwargs["agent"] == "deck_review"
    assert payload["deck"]["slides"][0] == {
        "title": "Slide 1", "bullets": ["Point 1"],
        "speaker_notes": "Explain point 1.", "time_minutes": 2,
    }
    assert set(payload["approved_outline"]["entries"][0]) == {
        "title", "objective", "required_points", "time_minutes",
    }


def test_review_lesson_collects_editorial_and_mechanical_issues(monkeypatch):
    deck, outline = _lesson()
    deck.slides[0].title = "Wrong title"
    deck.slides[1].time_minutes = 3
    assessment = _assessment()
    assessment.opening.status = "issue"
    assessment.opening.explanation = "Opening needs a learner orientation."
    assessment.objective_coverage[1].status = "missing"
    assessment.objective_coverage[1].explanation = "Point 2 was not taught."
    monkeypatch.setattr(deck_review, "generate", lambda *_a, **_k: assessment)

    result = deck_review.review_lesson(deck, outline)

    assert result.status == "issues"
    assert [(issue.slide_number, issue.category) for issue in result.issues] == [
        (1, "approved_outline"), (2, "approved_outline"),
        (1, "opening"), (2, "objective_coverage"),
    ]


def test_review_receives_instruction_and_only_approved_figure_descriptions(monkeypatch):
    deck, outline = _lesson()
    assessment = _assessment()
    assessment.objective_coverage[1].status = "missing"
    assessment.objective_coverage[1].explanation = "Provide the chart learners need for this exercise."

    def generate(prompt, *_args, **_kwargs):
        payload = json.loads(prompt)
        assert payload["teaching_instructions"] == "Include a chart on slide 2."
        assert payload["approved_figures"] == [{"slide_number": 1, "description": "An example diagram",
                                               "visible_key": {"1": "First marker"}}]
        return assessment

    monkeypatch.setattr(deck_review, "generate", generate)
    review = deck_review.review_lesson(
        deck, outline, teaching_instructions="Include a chart on slide 2.",
        figure_credits=[{"slide_number": 1, "alt_text": "An example diagram", "key": {"1": "First marker"},
                         "sha256": "private-record"}],
    )
    assert review.status == "issues"
    assert review.issues == (deck_review.LessonIssue(2, "objective_coverage",
                                                    "Provide the chart learners need for this exercise."),)


def test_review_failure_is_unavailable_and_keeps_mechanical_findings(monkeypatch):
    deck, outline = _lesson()
    deck.slides[0].title = "Wrong title"

    def fail(*_args, **_kwargs):
        raise IncompleteReply("Review reply was truncated.")

    monkeypatch.setattr(deck_review, "generate", fail)
    result = deck_review.review_lesson(deck, outline)

    assert result.status == "unavailable"
    assert result.error == "Review reply was truncated."
    assert result.issues[0].category == "approved_outline"


def test_missing_objective_check_never_passes(monkeypatch):
    deck, outline = _lesson()
    assessment = _assessment()
    assessment.objective_coverage.pop()
    monkeypatch.setattr(deck_review, "generate", lambda *_a, **_k: assessment)

    result = deck_review.review_lesson(deck, outline)

    assert result.status == "issues"
    assert result.issues == (deck_review.LessonIssue(
        2, "review_completeness", "Reviewer omitted this slide's objective check."),)
