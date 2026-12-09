from src import llm
from src.agents import outliner
from src.contracts import Outline, OutlineEntry, RequestSpec
from src.agents.outliner import classify_entry

def test_id_the_outliner_saw_is_not_fabricated():
    entry = OutlineEntry(
        title="Population of Interest",
        objective="Describe which patients this guideline applies to.",
        time_minutes=2,
        chunk_ids=["s10"],
    )
    result = classify_entry(entry, shown=[{"id": "s10"}], retrieved=[])
    assert result["fabricated"] == []
    assert result["unmatched"] == ["s10"]
    assert result["state"] == "UNSOURCED"

def test_id_never_shown_is_fabricated():
    entry = OutlineEntry(
        title="Splenic Injury Grading",
        objective="Grade splenic injuries using the AAST scale.",
        time_minutes=2,
        chunk_ids=["s99"],
    )
    result = classify_entry(entry, shown=[{"id": "s10"}], retrieved=[])
    assert result["fabricated"] == ["s99"]
    assert result["unmatched"] == []

def test_state_comes_from_retrieval_not_from_the_claim():
    entry = OutlineEntry(
        title="Overwhelming Post-Splenectomy Infection",
        objective="Describe the risk period and mortality of OPSI.",
        time_minutes=2,
    )
    result = classify_entry(entry, shown=[], retrieved=[{"id": "s1"}])
    assert result["state"] == "SOURCED"
    assert result["retrieved"] == ["s1"]

def test_material_plus_outside_source_is_partly_sourced():
    entry = OutlineEntry(
        title="FAST Ultrasound in Abdominal Trauma",
        objective="Explain the role and limitations of the FAST exam.",
        time_minutes=2,
        outside_sources=["EAST Practice Management Guidelines"],
    )
    result = classify_entry(entry, shown=[], retrieved=[{"id": "s0"}])
    assert result["state"] == "PARTLY SOURCED"


def test_long_outline_separates_coverage_preserving_order_sources_and_logging(monkeypatch):
    spec = RequestSpec(topic="Assessment", audience="Learners", duration_minutes=13,
                       teaching_instructions="Put a question on the final slide.")
    entries = [OutlineEntry(title=f"Slide {i}", objective="Explain the example",
                            required_points=["Example finding"], time_minutes=3 if i == 6 else 2,
                            reveal_prompts=["Which finding?"] if i == 6 else []) for i in range(1, 7)]
    chunks = [{"id": "page", "source": "Guide", "pages": "1", "text": "Brief preview",
               "full_text": "Full primary passage.", "kind": "primary"},
              {"id": "ref", "source": "Reference", "pages": "8", "text": "Full supplemental passage.",
               "kind": "supplemental"}]
    def generate(prompt, schema, **kwargs):
        assert kwargs["structured"] and all(text in prompt for text in ("Full primary passage.", "Full supplemental passage."))
        if schema is Outline:
            assert spec.teaching_instructions in prompt and "Instructor request" in prompt
            return Outline(topic=spec.topic, entries=entries)
        assert schema is outliner.EntryChecks
        entry = OutlineEntry.model_validate_json(prompt.split("\nEntry: ")[1])
        llm.record_usage({"slide": entry.title})
        return outliner.EntryChecks(checks=[outliner.PointCheck(point_number=1, passages=[], gap=entry.title)])

    monkeypatch.setattr(outliner, "generate", generate)
    usage = []
    with llm.capture_usage_log(usage):
        outline = outliner.outline_deck(spec, chunks, "Instructor request")
    assert outline.entries == entries
    assert [coverage.checks[0].gap for coverage in outline.coverage] == [entry.title for entry in entries]
    assert sorted(row["slide"] for row in usage) == [entry.title for entry in entries]
