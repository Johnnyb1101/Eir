from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator


RevealPrompt = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

class RequestSpec(BaseModel):
    topic: str
    duration_minutes: int = Field(gt=0)
    output_format: Literal["pptx", "docx", "pdf"] = "pptx"
    audience: str
    teaching_instructions: str = ""

class Citation(BaseModel):
    chunk_id: str
    source: str
    section: str
    pages: str
    kind: Literal["primary", "supplemental"] = "primary"
    url: str | None = None

    @property
    def has_slide_locator(self):
        locator = f"Slide {self.pages}"
        return self.pages.isdecimal() and (self.section == locator or self.section.startswith(f"{locator} — "))

class Slide(BaseModel):
    title: str
    bullets: list[str]
    speaker_notes: str
    time_minutes: int = Field(gt=0)
    citations: list[str] = Field(min_length=1)
    sources: list[Citation] = []
    reveal_prompts: list[RevealPrompt] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def matching_reveal_answers(self):
        if self.reveal_prompts and (
            len(self.reveal_prompts) != len(self.bullets) or any(not bullet.strip() for bullet in self.bullets)
        ):
            raise ValueError("Every reveal prompt needs one nonblank answer bullet in the same order")
        return self

class InstructorConfirmedSlide(Slide):
    citations: list[str]


class Deck(BaseModel):
    title: str
    slides: list[Slide | InstructorConfirmedSlide] = Field(min_length=1)

class OutlineEntry(BaseModel):
    model_config = {"extra": "forbid"}
    title: str
    objective: str
    required_points: list[str] = Field(default_factory=list)
    time_minutes: int = Field(gt=0, le=3)
    chunk_ids: list[str] = []
    outside_sources: list[str] = []
    reveal_prompts: list[RevealPrompt] = Field(default_factory=list, max_length=3)

    @field_validator("required_points")
    @classmethod
    def valid_required_points(cls, points: list[str]) -> list[str]:
        cleaned = [point.strip() for point in points]
        if any(not point for point in cleaned):
            raise ValueError("Required points must contain substantive text")
        if len({point.casefold() for point in cleaned}) != len(cleaned):
            raise ValueError("Required points must be distinct")
        return cleaned

class Outline(BaseModel):
    topic: str
    entries: list[OutlineEntry] = Field(min_length=1)

class SlideNote(BaseModel):
    slide_index: int = Field(ge=0)
    note: str

class SlideGrade(BaseModel):
    passed: bool
    problems: list[str] = []

class CriticVerdict(BaseModel):
    passed: bool
    notes: list[SlideNote] = []


class VisualTable(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str
    columns: list[str] = Field(min_length=1)
    rows: list[list[str]]
    footnotes: list[str]

    @model_validator(mode="after")
    def matching_columns(self):
        if any(len(row) != len(self.columns) for row in self.rows):
            raise ValueError("Every table row must match its column count")
        return self


class VisualNode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1)
    text: str = Field(min_length=1)


class VisualConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    from_id: str = Field(min_length=1)
    to_id: str = Field(min_length=1)
    label: str


class VisualInterpretation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str
    text: list[str]
    tables: list[VisualTable]
    nodes: list[VisualNode]
    connections: list[VisualConnection]
    chart_descriptions: list[str]
    uncertainties: list[str]

    @model_validator(mode="after")
    def valid_connections(self):
        ids = {node.id for node in self.nodes}
        if len(ids) != len(self.nodes):
            raise ValueError("Flowchart node IDs must be unique")
        if any(edge.from_id not in ids or edge.to_id not in ids
               for edge in self.connections):
            raise ValueError("Flowchart connections must reference existing nodes")
        if not any((self.text, self.tables, self.nodes,
                    self.chart_descriptions, self.uncertainties)):
            raise ValueError("Return extracted content or explain uncertainty")
        return self
