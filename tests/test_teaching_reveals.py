import json

import pytest
from pydantic import ValidationError

from src import pipeline
from src.agents import critic, deck_review, outliner, writer
from src.contracts import Deck, Outline, OutlineEntry, RequestSpec, Slide, SlideGrade
from src.source_pdf import SelectedPdf, SourcePage


AUDIENCE = "Experienced combat medics"
QUESTIONS = ["Which change matters on reassessment?", "What belongs in the handoff?"]
ANSWERS = ["Describe the change since the previous assessment.", "Report the findings and how they changed."]
ENTRY = OutlineEntry(title="Reassessment exercise", objective="Use reassessment findings in a handoff",
                     required_points=["Report how the findings changed"], time_minutes=2,
                     reveal_prompts=QUESTIONS)
TEXT = "Compare the findings with the previous assessment. Report the findings and how they changed."
PAGE = SourcePage("guide-s1", 1, "Reassessment", TEXT, TEXT)
SOURCE = SelectedPdf("guide.pdf", "Example guideline", "fingerprint", (PAGE,), (), "pdfium", 1, b"")


def make_slide(*, title=ENTRY.title, bullets=ANSWERS, reveal_prompts=(), notes="Explain what changed."):
    return Slide(title=title, bullets=list(bullets), speaker_notes=notes, time_minutes=2,
                 citations=[PAGE.id], reveal_prompts=list(reveal_prompts))


def checks(count):
    return outliner.EntryChecks(checks=[outliner.PointCheck(
        point_number=number, gap="", passages=[outliner.Passage(chunk_id=PAGE.id, quote=TEXT)],
    ) for number in range(1, count + 1)])


@pytest.mark.parametrize(("prompts", "bullets"), [
    (["   "], ["Answer"]),
    (["One", "Two", "Three", "Four"], ["Answer"] * 4),
    (QUESTIONS, ["Answer"]),
    (QUESTIONS, ["Answer", " "]),
])
def test_reveals_require_one_nonblank_answer_per_question(prompts, bullets):
    with pytest.raises(ValidationError):
        make_slide(bullets=bullets, reveal_prompts=prompts)


@pytest.mark.parametrize("instructions", ["Pose two reveal questions on the middle slide.",
                                          "Include a two-question knowledge check on the middle slide."])
def test_normal_draft_keeps_requested_middle_questions_and_retries_answer_count(monkeypatch, instructions):
    spec = RequestSpec(topic="Reassessment", duration_minutes=6, audience=AUDIENCE,
                       teaching_instructions=instructions)
    first = ENTRY.model_copy(update={"title": "Opening", "reveal_prompts": []})
    last = ENTRY.model_copy(update={"title": "Closing", "reveal_prompts": []})
    plan = outliner.GroundedOutline(topic=spec.topic, entries=[first, ENTRY, last],
                                    coverage=[checks(2), checks(4), checks(2)])

    def outline_generation(prompt, *_args, **_kwargs):
        assert spec.teaching_instructions in prompt
        assert "one row per reveal prompt" in prompt
        assert "Use reveal_prompts for a requested knowledge check, readback, or question-first slide" in prompt
        assert "changes on reassessment" in prompt
        return plan

    def draft_generation(prompt, _schema, *, system, slide_index, attempt, **_kwargs):
        assert AUDIENCE in prompt
        assert "nonclinical learners" in system
        entry = plan.entries[slide_index]
        if slide_index != 1:
            return make_slide(title=entry.title, bullets=[ANSWERS[0]], reveal_prompts=["Unrequested question?"])
        assert json.dumps(QUESTIONS) in prompt
        assert "one concise, source-supported answer bullet per question" in system
        if attempt == 1:
            return make_slide(bullets=[ANSWERS[0]])
        assert "Write exactly 2 nonblank answer bullets" in prompt
        return make_slide(reveal_prompts=["Replacement one?", "Replacement two?"])

    monkeypatch.setattr(outliner, "generate", outline_generation)
    monkeypatch.setattr(writer, "generate", draft_generation)
    monkeypatch.setattr(critic, "critique_slide", lambda *_a, **_k: SlideGrade(passed=True))
    prepared = pipeline.prepare_outline(spec, selected_source=SOURCE)
    assert [point.point for point in prepared.evidence[1].teaching_points[-2:]] == QUESTIONS
    assert not prepared.evidence[1].blocked
    draft = pipeline.build_deck(prepared)

    assert draft.attempts == [1, 2, 1]
    assert [slide.reveal_prompts for slide in draft.deck.slides] == [[], QUESTIONS, []]
    assert draft.deck.slides[1].bullets == ANSWERS


def test_outline_without_explicit_directions_omits_model_proposed_reveals(monkeypatch):
    spec = RequestSpec(topic="Reassessment", duration_minutes=2, audience="New learners")
    entry = ENTRY.model_copy(deep=True)
    plan = outliner.GroundedOutline(topic=spec.topic, entries=[entry], coverage=[checks(4)])
    monkeypatch.setattr(outliner, "generate", lambda *_a, **_k: plan)

    prepared = pipeline.prepare_outline(spec, selected_source=SOURCE)

    assert prepared.outline.entries[0].reveal_prompts == []
    assert not prepared.evidence[0].blocked


def test_unverified_reveal_question_blocks_source_checked_outline(monkeypatch):
    spec = RequestSpec(topic="Reassessment", duration_minutes=2, audience=AUDIENCE,
                       teaching_instructions="Show the questions before the answers.")
    plan = outliner.GroundedOutline(topic=spec.topic, entries=[ENTRY], coverage=[checks(3)])
    monkeypatch.setattr(outliner, "generate", lambda *_a, **_k: plan)

    prepared = pipeline.prepare_outline(spec, selected_source=SOURCE)

    assert prepared.evidence[0].teaching_points[-1].point == QUESTIONS[-1]
    assert prepared.evidence[0].blocked
    with pytest.raises(ValueError, match="Resolve the outline evidence gaps"):
        pipeline.build_deck(prepared)


@pytest.mark.parametrize("notes_only", [False, True])
def test_repair_keeps_approved_question_answer_pairs(monkeypatch, notes_only):
    current = make_slide(reveal_prompts=QUESTIONS)
    draft = pipeline.DeckDraft(Deck(title="Lesson", slides=[current]), [SlideGrade(passed=True)], [1], ())
    answers = ["Compare against the earlier assessment.", ANSWERS[1]]

    def generate(prompt, _schema, *, system, **_kwargs):
        data = json.loads(prompt)
        assert data["audience"] == AUDIENCE
        assert data["approved_outline"]["reveal_prompts"] == QUESTIONS
        assert ("Revise only the speaker notes" in system) == notes_only
        return make_slide(bullets=answers, notes="Discuss the comparison.")

    monkeypatch.setattr(writer, "generate", generate)
    monkeypatch.setattr(critic, "critique_slide", lambda *_a, **_k: SlideGrade(passed=True))
    revised, grade = pipeline.repair_draft_slide(
        draft, ENTRY, 0, [SOURCE.as_evidence(PAGE)], correction="Clarify the comparison.",
        attempt=2, audience=AUDIENCE, notes_only=notes_only,
    )

    assert grade.passed
    assert revised.deck.slides[0].reveal_prompts == QUESTIONS
    assert revised.deck.slides[0].bullets == (ANSWERS if notes_only else answers)
    assert revised.deck.slides[0].speaker_notes == "Discuss the comparison."


def test_critic_checks_question_claims_and_requires_answers_to_teach_the_objective(monkeypatch):
    slide = make_slide(reveal_prompts=QUESTIONS)

    def generate(prompt, schema, **_kwargs):
        assert "claims or assumptions in its setup" in prompt
        assert '"question 1":' in prompt
        rows = [dict(unit_id=unit, grounding="no_claim", claim_strength="not_applicable",
                     evidence=[], explanation="No claim.") for unit in
                ("title", "question 1", "question 2", "bullet 1", "bullet 2", "note 1")]
        rows[1] = dict(unit_id="question 1", grounding="supported", claim_strength="preserved",
                       evidence=[dict(chunk_id=PAGE.id, excerpt="Invented excerpt")], explanation="")
        objectives = [dict(point_id=n, status="covered", lesson_excerpt=QUESTIONS[0], explanation="")
                      for n in (1, 2, 3)]
        return schema.model_validate(dict(objective_checks=objectives, content_checks=rows, additional_problems=[]))

    monkeypatch.setattr(critic, "generate", generate)
    grade = critic.critique_slide(slide, ENTRY, [SOURCE.as_evidence(PAGE)])

    assert not grade.passed
    assert any("excerpt in the bullets or speaker notes" in problem for problem in grade.problems)
    assert "Question 1: Review did not provide verifiable excerpts from cited sources." in grade.problems


def test_whole_lesson_reviewer_can_flag_unsuitable_audience_depth(monkeypatch):
    slide = make_slide(reveal_prompts=QUESTIONS)
    draft = pipeline.DeckDraft(Deck(title="Lesson", slides=[slide]), [SlideGrade(passed=True)], [1], ())
    outline = Outline(topic="Lesson", entries=[ENTRY])

    def generate(prompt, schema, *, system, **_kwargs):
        data = json.loads(prompt)
        assert data["audience"] == AUDIENCE
        assert data["deck"]["slides"][0]["reveal_prompts"] == QUESTIONS
        assert data["approved_outline"]["entries"][0]["reveal_prompts"] == QUESTIONS
        assert "acting on a change during reassessment" in system
        passing = {"status": "satisfactory", "slide_number": 1, "explanation": ""}
        return schema.model_validate({
            "opening": passing, "closing": passing, "coherence": passing, "repetition": passing,
            "objective_coverage": [{"slide_number": 1, "status": "covered", "explanation": ""}],
            "audience_fit": {"status": "issue", "slide_number": 1,
                             "explanation": "The lesson does not ask learners to interpret the changes."},
        })

    monkeypatch.setattr(deck_review, "generate", generate)
    reviewed = pipeline.review_draft(draft, outline, audience=AUDIENCE)

    assert reviewed.lesson_review.status == "issues"
    assert reviewed.lesson_review.issues[0].category == "audience_fit"
