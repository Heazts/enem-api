"""Pydantic contracts for API v1.

Two rules shape these models:

* ``correct_answer`` is only ever present on a schema that the caller explicitly
  asked for, and there is no second field, ordering signal or identifier from
  which it could be recovered.
* Any value that was inferred rather than published carries the method and
  confidence next to it, so a consumer can always tell official data from a
  derived guess.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Any, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

T = TypeVar("T")


def _as_utc(value: datetime) -> datetime:
    """Every stored date-time is UTC, but SQLite gives it back without saying so."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


UtcDateTime = Annotated[datetime, AfterValidator(_as_utc)]


def _without_nul(value: str) -> str:
    if "\0" in value:
        raise ValueError("must not contain NUL characters")
    return value


# PostgreSQL stores no NUL.
FreeText = Annotated[str, AfterValidator(_without_nul)]


class Pagination(BaseModel):
    page: int
    limit: int
    total: int
    total_pages: int
    has_next: bool
    has_previous: bool


class Envelope(BaseModel, Generic[T]):
    data: T
    pagination: Pagination | None = None
    meta: dict[str, Any] = Field(default_factory=lambda: {"api_version": "v1"})


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: Any | None = None


class ErrorResponse(BaseModel):
    error: ErrorDetail


class AreaOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    slug: str
    name: str


class DisciplineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    slug: str
    name: str
    area_id: str | None = None


class TopicOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    slug: str
    name: str
    depth: int
    parent_id: str | None = None
    discipline_id: str | None = None
    source_document_id: str | None = None
    source_page: int | None = None


class SkillOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    code: str
    description: str
    area_id: str | None = None
    competency_id: str | None = None
    competency_code: str | None = None
    source_document_id: str | None = None
    source_page: int | None = None


class ClassifiedDiscipline(BaseModel):
    id: str
    name: str
    slug: str
    area_id: str | None = None
    classification_method: str
    confidence_score: float | None = None
    verified: bool
    source_document_id: str | None = None
    source_page: int | None = None
    verified_by: str | None = None
    verified_at: UtcDateTime | None = None


class ClassifiedTopic(BaseModel):
    """A topic link that always states how it was assigned."""

    id: str
    name: str
    slug: str
    relevance: float | None = None
    classification_method: str
    confidence_score: float | None = None
    verified: bool
    source_document_id: str | None = None
    source_page: int | None = None
    verified_by: str | None = None
    verified_at: UtcDateTime | None = None


class ClassifiedSkill(BaseModel):
    id: str
    code: str
    competency_code: str | None = None
    description: str
    classification_method: str
    confidence_score: float | None = None
    is_official: bool
    verified: bool
    source_document_id: str | None = None
    source_page: int | None = None
    verified_by: str | None = None
    verified_at: UtcDateTime | None = None


class QuestionResponseStats(BaseModel):
    respondents: int = 0
    correct_responses: int = 0
    correct_percentage: float | None = None
    observed_difficulty: str | None = None
    source: Literal["platform"] = "platform"


class QuestionAttemptRequest(BaseModel):
    selected_answer: Literal["A", "B", "C", "D", "E"]
    participant_id: UUID


class QuestionAttemptOut(QuestionResponseStats):
    question_id: str
    is_correct: bool


class AlternativeOut(BaseModel):
    letter: str
    text: str | None
    # Set when the alternative is a diagram rather than text (common in maths
    # and science). Exactly one of ``text`` / ``image_url`` carries the content.
    image_url: str | None = None


class AssetOut(BaseModel):
    id: str
    asset_type: str
    url: str | None
    mime_type: str | None
    width: int | None
    height: int | None
    alt_text: str | None
    alt_text_generated_by_ai: bool
    caption: str | None
    source_page: int | None
    hash: str | None
    # Null when the bytes are the ones embedded in the PDF. Otherwise says why
    # the image had to be re-rendered to be displayable, so a derived image is
    # never presented as the untouched original. ``hash`` always refers to the
    # original embedded stream.
    render_note: str | None = None


class OccurrenceOut(BaseModel):
    booklet_id: str
    booklet_stable_key: str | None = None
    booklet_color: str | None = None
    day: int | None = None
    number: int
    page: int | None = None


class SourceOut(BaseModel):
    organization: str
    type: str
    url: str | None
    source_page_url: str | None
    original_filename: str | None
    document_sha256: str | None
    page: int | None
    retrieved_at: UtcDateTime | None
    is_official: bool
    license_note: str | None = None
    redistributable: bool | None = None
    # "glyph-names" when the PDF had no usable character map and the text was
    # read back through the glyph names of its embedded fonts; null when it came
    # straight from the text layer.
    text_recovery: str | None = None


class DifficultyOut(BaseModel):
    value: str
    source: str | None = None
    confidence: float | None = None
    is_official: bool = False


class QuestionBase(BaseModel):
    id: str
    year: int
    application: str
    number: int | None
    language: str
    area: AreaOut | None = None
    disciplines: list[ClassifiedDiscipline] = Field(default_factory=list)
    topics: list[ClassifiedTopic] = Field(default_factory=list)
    skills: list[ClassifiedSkill] = Field(default_factory=list)
    response_stats: QuestionResponseStats = Field(default_factory=QuestionResponseStats)
    statement: str | None
    statement_html: str | None = None
    statement_markdown: str | None = None
    support_text: str | None = None
    alternatives: list[AlternativeOut] = Field(default_factory=list)
    assets: list[AssetOut] = Field(default_factory=list)
    cancelled: bool
    difficulty: DifficultyOut
    has_image: bool
    has_source_text: bool = Field(description='The text contains "Disponível em", the way the exam credits a source')
    status: str
    data_quality_score: float | None
    extraction_confidence: float | None
    occurrences: list[OccurrenceOut] = Field(default_factory=list)
    source: SourceOut | None = None
    created_at: UtcDateTime | None = None
    updated_at: UtcDateTime | None = None


class QuestionPublic(QuestionBase):
    """Default shape: contains no answer information whatsoever."""


class AnswerSourceErratumOut(BaseModel):
    """The official key is not the file the INEP page links for this booklet."""

    published_url: str | None
    corrected_url: str
    reason: str | None


class QuestionWithAnswer(QuestionBase):
    """Only returned when the caller asks for it and is authorised."""

    correct_answer: str | None = None
    answer_is_official: bool | None = None
    answer_source_page: int | None = None
    answer_source_erratum: AnswerSourceErratumOut | None = None


class YearOut(BaseModel):
    year: int
    questions: int
    published: int
    exams: int


class ExamOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    year: int
    application: str
    application_label: str | None
    source_page_url: str | None


class BookletOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    stable_key: str
    day: int | None
    booklet_number: int | None
    color: str | None
    label: str | None
    is_accessible: bool


class FacetBucket(BaseModel):
    key: str
    label: str | None = None
    count: int


class FacetsOut(BaseModel):
    years: list[FacetBucket]
    areas: list[FacetBucket]
    applications: list[FacetBucket] = Field(default_factory=list)
    languages: list[FacetBucket]
    difficulty: list[FacetBucket]
    status: list[FacetBucket]


class CountOut(BaseModel):
    count: int


class QuestionReportRequest(BaseModel):
    category: Literal["statement", "alternatives", "answer", "image", "source", "other"]
    description: FreeText = Field(min_length=5, max_length=2000)


class QuestionReportOut(BaseModel):
    id: str
    question_id: str
    category: str
    status: str


class ReviewAlternativeCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    letter: Literal["A", "B", "C", "D", "E"]
    text: FreeText = Field(max_length=10000)


class QuestionReviewDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["publish", "reject", "reopen"]
    note: FreeText = Field(min_length=5, max_length=2000)
    area_slug: str | None = Field(default=None, min_length=1, max_length=60)
    statement: FreeText | None = Field(default=None, min_length=1, max_length=20000)
    alternatives: list[ReviewAlternativeCorrection] | None = Field(default=None, min_length=5, max_length=5)
    answer_letter: Literal["A", "B", "C", "D", "E"] | None = None
    answer_source_document_id: str | None = None
    answer_source_page: int | None = Field(default=None, ge=1, le=1000)

    @model_validator(mode="after")
    def validate_answer_source_pair(self):
        if (self.answer_source_document_id is None) != (self.answer_source_page is None):
            raise ValueError("answer source document and page must be supplied together")
        if self.answer_letter is None and self.answer_source_document_id is not None:
            raise ValueError("answer source is only valid when an answer letter is supplied")
        return self


class ReviewQuestionOut(BaseModel):
    id: str
    year: int
    application: str
    language: str
    status: str
    review_status: str | None
    area_slug: str | None
    statement: str | None
    alternatives: list[AlternativeOut]
    official_answer: str | None
    source_url: str | None
    source_sha256: str | None
    source_page: int | None
    flags: list[str]
    # Blocking validation codes recorded by the importer (MISSING_ANSWER_KEY,
    # UNDECODABLE_STATEMENT, ANSWER_CONFLICT, ...).
    review_reasons: list[str] = []
    report_count: int


class QuestionReviewDecisionOut(BaseModel):
    id: str
    status: str
    review_status: str | None
    version: int
    flags: list[str]


class QuestionReportAdminOut(BaseModel):
    id: str
    question_id: str
    category: str
    description: str
    status: str
    resolution_note: str | None
    created_at: UtcDateTime


class QuestionReportResolutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["investigating", "resolved", "dismissed"]
    resolution_note: FreeText | None = Field(default=None, min_length=5, max_length=2000)


class DatasetOut(BaseModel):
    version: str
    questions: int
    published_questions: int
    source_documents: int
    exams: int
    years_available: list[int]
    last_updated_at: UtcDateTime | None


class StatsOut(BaseModel):
    total_questions: int
    published_questions: int
    total_exams: int
    total_booklets: int
    total_assets: int
    source_documents: int
    years_available: list[int]
    questions_by_year: dict[int, int]
    questions_by_area: dict[str, int]
    questions_by_language: dict[str, int]
    questions_by_status: dict[str, int]


MAX_SIMULATION_QUESTIONS = 180

_DropRepeats = AfterValidator(lambda values: list(dict.fromkeys(values)))
_Slugs = Annotated[list[Annotated[str, Field(max_length=120)]], Field(max_length=50), _DropRepeats]
_Years = Annotated[list[Annotated[int, Field(ge=1998, le=2100)]], Field(max_length=50), _DropRepeats]
_QuestionIds = Annotated[list[Annotated[str, Field(max_length=36)]], Field(max_length=5000), _DropRepeats]


class SimulationRequest(BaseModel):
    questions: int = Field(default=45, ge=1, le=MAX_SIMULATION_QUESTIONS)
    areas: _Slugs | None = None
    years: _Years | None = None
    disciplines: _Slugs | None = None
    languages: _Slugs | None = None
    exclude_ids: _QuestionIds | None = None
    seed: int | None = Field(default=None, ge=-(2**63), lt=2**63)


class SimulationOut(BaseModel):
    requested: int
    returned: int
    seed: int | None
    questions: list[QuestionPublic | QuestionWithAnswer]


class SimulationGradeAnswer(BaseModel):
    question_id: str = Field(min_length=1, max_length=36)
    selected_answer: Literal["A", "B", "C", "D", "E"] | None = None


class SimulationGradeRequest(BaseModel):
    answers: list[SimulationGradeAnswer] = Field(min_length=1, max_length=MAX_SIMULATION_QUESTIONS)

    @model_validator(mode="after")
    def question_ids_are_unique(self) -> SimulationGradeRequest:
        question_ids = [answer.question_id for answer in self.answers]
        if len(question_ids) != len(set(question_ids)):
            raise ValueError("answers must contain unique question ids")
        return self


class SimulationGradeItem(BaseModel):
    question_id: str
    selected_answer: Literal["A", "B", "C", "D", "E"] | None
    correct_answer: Literal["A", "B", "C", "D", "E"] | None
    is_correct: bool | None
    answer_is_official: bool | None
    answer_source_page: int | None


class HealthOut(BaseModel):
    status: Literal["ok"]
    version: str


class ReadyOut(BaseModel):
    status: Literal["ready", "degraded"]
    database: bool
    questions_available: int
