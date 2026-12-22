"""Domain model for the ENEM API.

Design rules enforced by this schema:

1. Provenance is mandatory. Every published question can be traced
   question -> occurrence -> booklet -> exam -> source_document -> page -> URL.
2. Official data and inferred data never share a column. Anything produced by a
   heuristic or a model carries its own ``*_source`` / ``*_method`` /
   ``confidence`` columns and ``is_official`` stays False.
3. A logical ``Question`` is distinct from its ``QuestionOccurrence`` (its
   position inside one booklet), because the same question carries different
   numbers across booklet colours.
4. Answer keys are keyed by (question, language) because the ENEM foreign
   language block has a different key for Ingles and Espanhol.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.session import Base


def new_uuid() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------


class Source(TimestampMixin, Base):
    """A publishing organisation, e.g. INEP."""

    __tablename__ = "sources"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    organization: Mapped[str] = mapped_column(String(120), index=True)
    slug: Mapped[str] = mapped_column(String(60), unique=True)
    homepage_url: Mapped[str | None] = mapped_column(String(1000))
    is_official: Mapped[bool] = mapped_column(Boolean, default=True)

    documents: Mapped[list[SourceDocument]] = relationship(back_populates="source")


class SourceDocument(TimestampMixin, Base):
    """One retrieved file (usually a PDF) with its integrity hash.

    ``sha256`` is computed over the exact bytes retrieved, so an import can be
    replayed and verified against the original publication.
    """

    __tablename__ = "source_documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id"), index=True)

    url: Mapped[str] = mapped_column(String(1000), index=True)
    source_page_url: Mapped[str | None] = mapped_column(String(1000))
    original_filename: Mapped[str | None] = mapped_column(String(400))
    media_type: Mapped[str | None] = mapped_column(String(120))

    kind: Mapped[str] = mapped_column(String(40), index=True)  # prova | gabarito | outro
    year: Mapped[int | None] = mapped_column(Integer, index=True)

    sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    byte_size: Mapped[int | None] = mapped_column(Integer)
    page_count: Mapped[int | None] = mapped_column(Integer)
    local_path: Mapped[str | None] = mapped_column(String(1000))
    retrieved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when the source page links another file under this document's booklet
    # and a curated erratum (data/metadata/errata.json) names this one instead:
    # the published link, the reason and the evidence. Null for documents taken
    # straight from the page.
    erratum: Mapped[dict | None] = mapped_column(JSON)

    # Licensing posture. Defaults are deliberately conservative.
    redistributable: Mapped[bool] = mapped_column(Boolean, default=False)
    display_allowed: Mapped[bool] = mapped_column(Boolean, default=True)
    download_allowed: Mapped[bool] = mapped_column(Boolean, default=False)
    source_only: Mapped[bool] = mapped_column(Boolean, default=False)
    license_note: Mapped[str | None] = mapped_column(Text)

    source: Mapped[Source] = relationship(back_populates="documents")

    __table_args__ = (UniqueConstraint("url", "sha256", name="uq_source_document_url_hash"),)


# ---------------------------------------------------------------------------
# Exam structure
# ---------------------------------------------------------------------------


class Exam(TimestampMixin, Base):
    __tablename__ = "exams"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    year: Mapped[int] = mapped_column(Integer, index=True)
    application: Mapped[str] = mapped_column(String(60), index=True)
    application_label: Mapped[str | None] = mapped_column(String(255))
    source_page_url: Mapped[str | None] = mapped_column(String(1000))

    booklets: Mapped[list[ExamBooklet]] = relationship(back_populates="exam", cascade="all, delete-orphan")

    __table_args__ = (
        UniqueConstraint("year", "application", name="uq_exam_year_application"),
        Index("ix_exams_year_application", "year", "application"),
    )


class ExamBooklet(TimestampMixin, Base):
    """A physical booklet: one day, one number, one colour."""

    __tablename__ = "exam_booklets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    exam_id: Mapped[str] = mapped_column(ForeignKey("exams.id"), index=True)

    day: Mapped[int | None] = mapped_column(Integer, index=True)
    booklet_number: Mapped[int | None] = mapped_column(Integer)
    color: Mapped[str | None] = mapped_column(String(40), index=True)
    label: Mapped[str | None] = mapped_column(String(255))
    stable_key: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    is_accessible: Mapped[bool] = mapped_column(Boolean, default=False)

    exam: Mapped[Exam] = relationship(back_populates="booklets")
    occurrences: Mapped[list[QuestionOccurrence]] = relationship(back_populates="booklet")


# ---------------------------------------------------------------------------
# Taxonomy
# ---------------------------------------------------------------------------


class Area(TimestampMixin, Base):
    __tablename__ = "areas"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    slug: Mapped[str] = mapped_column(String(60), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(160))


class Discipline(TimestampMixin, Base):
    __tablename__ = "disciplines"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    area_id: Mapped[str | None] = mapped_column(ForeignKey("areas.id"), index=True)
    slug: Mapped[str] = mapped_column(String(60), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(160))


class Topic(TimestampMixin, Base):
    """Hierarchical subject taxonomy (assunto / subassunto)."""

    __tablename__ = "topics"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    discipline_id: Mapped[str | None] = mapped_column(ForeignKey("disciplines.id"), index=True)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("topics.id"), index=True)
    slug: Mapped[str] = mapped_column(String(120), index=True)
    name: Mapped[str] = mapped_column(String(200))
    depth: Mapped[int] = mapped_column(Integer, default=0)
    source_document_id: Mapped[str | None] = mapped_column(
        ForeignKey("source_documents.id", name="fk_topics_source_document_id"), index=True
    )
    source_page: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (UniqueConstraint("discipline_id", "slug", name="uq_topic_discipline_slug"),)


class Competency(TimestampMixin, Base):
    __tablename__ = "competencies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    area_id: Mapped[str | None] = mapped_column(ForeignKey("areas.id"), index=True)
    code: Mapped[str] = mapped_column(String(20), index=True)
    description: Mapped[str] = mapped_column(Text)
    source_document_id: Mapped[str | None] = mapped_column(ForeignKey("source_documents.id"))
    source_page: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (UniqueConstraint("area_id", "code", name="uq_competency_area_code"),)


class Skill(TimestampMixin, Base):
    """Habilidade (H1..H30) from the ENEM reference matrix."""

    __tablename__ = "skills"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    competency_id: Mapped[str | None] = mapped_column(ForeignKey("competencies.id"), index=True)
    area_id: Mapped[str | None] = mapped_column(ForeignKey("areas.id"), index=True)
    code: Mapped[str] = mapped_column(String(20), index=True)
    description: Mapped[str] = mapped_column(Text)
    source_document_id: Mapped[str | None] = mapped_column(ForeignKey("source_documents.id"))
    source_page: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (UniqueConstraint("area_id", "code", name="uq_skill_area_code"),)


# ---------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------

QUESTION_STATUSES = (
    "pending",
    "processing",
    "needs_review",
    "validated",
    "published",
    "rejected",
)

DIFFICULTIES = ("very_easy", "easy", "medium", "hard", "very_hard", "unknown")


class Question(TimestampMixin, Base):
    """A logical question, independent of the booklet it appeared in."""

    __tablename__ = "questions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)

    year: Mapped[int] = mapped_column(Integer, index=True)
    application: Mapped[str] = mapped_column(String(60), index=True)
    area_id: Mapped[str | None] = mapped_column(ForeignKey("areas.id"), index=True)

    # Language of the question itself. The foreign-language block is en/es;
    # everything else is pt-BR.
    language: Mapped[str] = mapped_column(String(10), default="pt-BR", index=True)

    # Content, preserved at several fidelity levels (spec section 13).
    statement_plain_text: Mapped[str | None] = mapped_column(Text)
    statement_html: Mapped[str | None] = mapped_column(Text)
    statement_markdown: Mapped[str | None] = mapped_column(Text)
    statement_latex: Mapped[str | None] = mapped_column(Text)
    support_text: Mapped[str | None] = mapped_column(Text)
    raw_text: Mapped[str | None] = mapped_column(Text)

    # Deduplication + idempotency.
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    duplicate_of_id: Mapped[str | None] = mapped_column(ForeignKey("questions.id"), index=True)
    duplicate_confidence: Mapped[float | None] = mapped_column(Float)

    cancelled: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    cancelled_source_document_id: Mapped[str | None] = mapped_column(ForeignKey("source_documents.id"))

    # Difficulty is never asserted as official unless a source says so.
    difficulty: Mapped[str] = mapped_column(String(20), default="unknown")
    difficulty_source: Mapped[str | None] = mapped_column(String(40))
    difficulty_confidence: Mapped[float | None] = mapped_column(Float)

    # IRT parameters, only ever filled from a verifiable source.
    irt_a: Mapped[float | None] = mapped_column(Float)
    irt_b: Mapped[float | None] = mapped_column(Float)
    irt_c: Mapped[float | None] = mapped_column(Float)
    irt_source_document_id: Mapped[str | None] = mapped_column(ForeignKey("source_documents.id"))

    # Content feature flags, derived from extracted assets/text.
    has_image: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    has_table: Mapped[bool] = mapped_column(Boolean, default=False)
    has_equation: Mapped[bool] = mapped_column(Boolean, default=False)
    has_source_text: Mapped[bool] = mapped_column(Boolean, default=False)

    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    data_quality_score: Mapped[float | None] = mapped_column(Float, index=True)
    extraction_confidence: Mapped[float | None] = mapped_column(Float)

    review_status: Mapped[str | None] = mapped_column(String(30))
    reviewed_by: Mapped[str | None] = mapped_column(String(120))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Why the importer held the question back: the blocking validation codes
    # (MISSING_ANSWER_KEY, UNDECODABLE_STATEMENT, ANSWER_CONFLICT, ...). Lets the
    # review queue be triaged without re-running the import. Null once published.
    review_reasons: Mapped[list | None] = mapped_column(JSON)

    # How the text was obtained when it did not come straight from the PDF text
    # layer. "glyph-names": part of it was read back through the glyph names of
    # the embedded font because the PDF carried no usable character map (see
    # importer/glyph_recovery.py). Null means the text layer was used as is.
    text_recovery: Mapped[str | None] = mapped_column(String(40))

    alternatives: Mapped[list[QuestionAlternative]] = relationship(
        back_populates="question", cascade="all, delete-orphan"
    )
    occurrences: Mapped[list[QuestionOccurrence]] = relationship(
        back_populates="question", cascade="all, delete-orphan"
    )
    assets: Mapped[list[QuestionAsset]] = relationship(back_populates="question", cascade="all, delete-orphan")
    answer_keys: Mapped[list[AnswerKey]] = relationship(back_populates="question", cascade="all, delete-orphan")
    aliases: Mapped[list[QuestionAlias]] = relationship(back_populates="question", cascade="all, delete-orphan")

    __table_args__ = (
        CheckConstraint(
            "status in ('pending','processing','needs_review','validated','published','rejected')",
            name="ck_question_status",
        ),
        Index("ix_questions_year_area", "year", "area_id"),
        Index("ix_questions_status_year", "status", "year"),
    )


class QuestionAlias(TimestampMixin, Base):
    """The id of a copy that was joined into another question, and still reaches it."""

    __tablename__ = "question_aliases"

    old_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)

    question: Mapped[Question] = relationship(back_populates="aliases")


class QuestionOccurrence(TimestampMixin, Base):
    """Where a logical question physically appeared: booklet + number + page."""

    __tablename__ = "question_occurrences"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    booklet_id: Mapped[str] = mapped_column(ForeignKey("exam_booklets.id"), index=True)
    source_document_id: Mapped[str | None] = mapped_column(ForeignKey("source_documents.id"), index=True)

    number: Mapped[int] = mapped_column(Integer, index=True)
    page: Mapped[int | None] = mapped_column(Integer)
    # Letter the official key of *this booklet* gives the question at this
    # number. The same logical question appears in every booklet colour under a
    # different number, so each colour's key is an independent statement about
    # it; when they disagree the question is held for review instead of
    # publishing whichever key happened to be imported first.
    official_letter: Mapped[str | None] = mapped_column(String(1))

    # Bounding box on the page, for side-by-side audit against the PDF.
    bbox_x: Mapped[float | None] = mapped_column(Float)
    bbox_y: Mapped[float | None] = mapped_column(Float)
    bbox_width: Mapped[float | None] = mapped_column(Float)
    bbox_height: Mapped[float | None] = mapped_column(Float)

    question: Mapped[Question] = relationship(back_populates="occurrences")
    booklet: Mapped[ExamBooklet] = relationship(back_populates="occurrences")

    __table_args__ = (
        # A booklet number is unique per language variant of the booklet, so the
        # foreign-language block (same number, different language) is allowed.
        UniqueConstraint("booklet_id", "number", "question_id", name="uq_occurrence_booklet_number_question"),
    )


class QuestionAlternative(TimestampMixin, Base):
    __tablename__ = "question_alternatives"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)

    letter: Mapped[str] = mapped_column(String(1))
    text_plain: Mapped[str | None] = mapped_column(Text)
    text_html: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, default=0)

    # Maths and science questions answer with diagrams: the alternative has no
    # text and its content is the figure printed beside the letter.
    asset_id: Mapped[str | None] = mapped_column(ForeignKey("question_assets.id"), index=True)

    question: Mapped[Question] = relationship(back_populates="alternatives")

    __table_args__ = (
        UniqueConstraint("question_id", "letter", name="uq_alternative_question_letter"),
        CheckConstraint("letter in ('A','B','C','D','E')", name="ck_alternative_letter"),
    )


class AnswerKey(TimestampMixin, Base):
    """Official answer, scoped by language.

    The ENEM day-1 foreign language block (questions 1-5) has a different
    correct letter for Ingles and Espanhol, so the key is stored per language
    rather than per question.
    """

    __tablename__ = "answer_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    source_document_id: Mapped[str | None] = mapped_column(ForeignKey("source_documents.id"), index=True)

    letter: Mapped[str | None] = mapped_column(String(1))
    language: Mapped[str] = mapped_column(String(10), default="pt-BR")

    is_official: Mapped[bool] = mapped_column(Boolean, default=True)
    # A non-official suggestion never overwrites the official letter.
    suggested_letter: Mapped[str | None] = mapped_column(String(1))
    suggestion_method: Mapped[str | None] = mapped_column(String(60))
    confidence: Mapped[float | None] = mapped_column(Float)
    source_page: Mapped[int | None] = mapped_column(Integer)

    question: Mapped[Question] = relationship(back_populates="answer_keys")
    source_document: Mapped[SourceDocument | None] = relationship()

    __table_args__ = (
        UniqueConstraint("question_id", "language", name="uq_answer_question_language"),
        CheckConstraint("letter is null or letter in ('A','B','C','D','E')", name="ck_answer_letter"),
    )


class QuestionAsset(TimestampMixin, Base):
    """An image or figure belonging to a question."""

    __tablename__ = "question_assets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    source_document_id: Mapped[str | None] = mapped_column(ForeignKey("source_documents.id"))

    asset_type: Mapped[str] = mapped_column(String(40), default="image")
    file_url: Mapped[str | None] = mapped_column(String(1000))
    storage_key: Mapped[str | None] = mapped_column(String(1000))
    original_file_name: Mapped[str | None] = mapped_column(String(400))
    mime_type: Mapped[str | None] = mapped_column(String(120))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    byte_size: Mapped[int | None] = mapped_column(Integer)

    alt_text: Mapped[str | None] = mapped_column(Text)
    alt_text_generated_by_ai: Mapped[bool] = mapped_column(Boolean, default=False)
    caption: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, default=0)

    # Null when the embedded stream is served byte-for-byte. Otherwise names why
    # it had to be re-rendered (CMYK, an inversion array, a transparency mask,
    # JPEG 2000), so a derived image is never mistaken for the original bytes.
    render_note: Mapped[str | None] = mapped_column(String(120))

    source_page: Mapped[int | None] = mapped_column(Integer)
    bbox_x: Mapped[float | None] = mapped_column(Float)
    bbox_y: Mapped[float | None] = mapped_column(Float)
    bbox_width: Mapped[float | None] = mapped_column(Float)
    bbox_height: Mapped[float | None] = mapped_column(Float)
    hash: Mapped[str | None] = mapped_column(String(64), index=True)

    question: Mapped[Question] = relationship(back_populates="assets")


# ---------------------------------------------------------------------------
# Classification links (always carry method + confidence)
# ---------------------------------------------------------------------------


class QuestionDiscipline(TimestampMixin, Base):
    __tablename__ = "question_disciplines"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    discipline_id: Mapped[str] = mapped_column(ForeignKey("disciplines.id"), index=True)
    classification_method: Mapped[str] = mapped_column(String(40), default="heuristic")
    confidence_score: Mapped[float | None] = mapped_column(Float)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    source_document_id: Mapped[str | None] = mapped_column(
        ForeignKey("source_documents.id", name="fk_question_disciplines_source_document_id"),
        index=True,
    )
    source_page: Mapped[int | None] = mapped_column(Integer)
    verified_by: Mapped[str | None] = mapped_column(String(120))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("question_id", "discipline_id", name="uq_question_discipline"),)


class QuestionTopic(TimestampMixin, Base):
    __tablename__ = "question_topics"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    topic_id: Mapped[str] = mapped_column(ForeignKey("topics.id"), index=True)
    relevance: Mapped[float | None] = mapped_column(Float)
    classification_method: Mapped[str] = mapped_column(String(40), default="heuristic")
    confidence_score: Mapped[float | None] = mapped_column(Float)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    source_document_id: Mapped[str | None] = mapped_column(
        ForeignKey("source_documents.id", name="fk_question_topics_source_document_id"),
        index=True,
    )
    source_page: Mapped[int | None] = mapped_column(Integer)
    verified_by: Mapped[str | None] = mapped_column(String(120))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("question_id", "topic_id", name="uq_question_topic"),)


class QuestionSkill(TimestampMixin, Base):
    __tablename__ = "question_skills"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    skill_id: Mapped[str] = mapped_column(ForeignKey("skills.id"), index=True)
    classification_method: Mapped[str] = mapped_column(String(40), default="ai")
    confidence_score: Mapped[float | None] = mapped_column(Float)
    is_official: Mapped[bool] = mapped_column(Boolean, default=False)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    model_name: Mapped[str | None] = mapped_column(String(120))
    model_version: Mapped[str | None] = mapped_column(String(60))
    prompt_version: Mapped[str | None] = mapped_column(String(60))
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_document_id: Mapped[str | None] = mapped_column(
        ForeignKey("source_documents.id", name="fk_question_skills_source_document_id"),
        index=True,
    )
    source_page: Mapped[int | None] = mapped_column(Integer)
    verified_by: Mapped[str | None] = mapped_column(String(120))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("question_id", "skill_id", name="uq_question_skill"),)


class QuestionSolution(TimestampMixin, Base):
    """Educational content, deliberately separate from the official record."""

    __tablename__ = "question_solutions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)

    solution: Mapped[str | None] = mapped_column(Text)
    short_explanation: Mapped[str | None] = mapped_column(Text)
    detailed_explanation: Mapped[str | None] = mapped_column(Text)
    alternative_analysis: Mapped[dict | None] = mapped_column(JSON)

    author: Mapped[str | None] = mapped_column(String(160))
    source_type: Mapped[str] = mapped_column(String(30), default="ai")  # official|human|ai
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    model_name: Mapped[str | None] = mapped_column(String(120))
    model_version: Mapped[str | None] = mapped_column(String(60))
    prompt_version: Mapped[str | None] = mapped_column(String(60))


class QuestionVersion(TimestampMixin, Base):
    """Immutable history: corrections never silently overwrite."""

    __tablename__ = "question_versions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    snapshot: Mapped[dict] = mapped_column(JSON)
    change_reason: Mapped[str | None] = mapped_column(Text)
    changed_by: Mapped[str | None] = mapped_column(String(120))

    __table_args__ = (UniqueConstraint("question_id", "version", name="uq_question_version"),)


class QuestionStatistic(TimestampMixin, Base):
    __tablename__ = "question_statistics"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    metric: Mapped[str] = mapped_column(String(60))
    value: Mapped[float | None] = mapped_column(Float)
    source_document_id: Mapped[str | None] = mapped_column(ForeignKey("source_documents.id"))
    is_official: Mapped[bool] = mapped_column(Boolean, default=False)


# ---------------------------------------------------------------------------
# Import bookkeeping
# ---------------------------------------------------------------------------


class ImportJob(TimestampMixin, Base):
    __tablename__ = "import_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    kind: Mapped[str] = mapped_column(String(60))
    target: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stats: Mapped[dict | None] = mapped_column(JSON)

    errors: Mapped[list[ImportIssue]] = relationship(back_populates="job")


class ImportIssue(TimestampMixin, Base):
    """One failure recorded during an import run (table: import_errors)."""

    __tablename__ = "import_errors"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    job_id: Mapped[str] = mapped_column(ForeignKey("import_jobs.id"), index=True)
    stage: Mapped[str] = mapped_column(String(60))
    message: Mapped[str] = mapped_column(Text)
    context: Mapped[dict | None] = mapped_column(JSON)

    job: Mapped[ImportJob] = relationship(back_populates="errors")


# ---------------------------------------------------------------------------
# Access control and audit
# ---------------------------------------------------------------------------


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(30), default="viewer")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class ApiKey(TimestampMixin, Base):
    """API keys are stored as hashes only; the plaintext is shown once."""

    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    prefix: Mapped[str] = mapped_column(String(24), index=True)
    key_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    scopes: Mapped[str] = mapped_column(String(400), default="read")
    rate_limit: Mapped[int | None] = mapped_column(Integer)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QuestionReport(TimestampMixin, Base):
    """User-submitted report for an extracted question."""

    __tablename__ = "question_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    category: Mapped[str] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)
    resolution_note: Mapped[str | None] = mapped_column(Text)

    question: Mapped[Question] = relationship()

    __table_args__ = (
        CheckConstraint(
            "category in ('statement','alternatives','answer','image','source','other')",
            name="ck_question_report_category",
        ),
        CheckConstraint(
            "status in ('open','investigating','resolved','dismissed')",
            name="ck_question_report_status",
        ),
    )


class QuestionAttempt(TimestampMixin, Base):
    """One current answer per pseudonymous browser and question."""

    __tablename__ = "question_attempts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    participant_hash: Mapped[str] = mapped_column(String(64))
    selected_answer: Mapped[str] = mapped_column(String(1))
    is_correct: Mapped[bool] = mapped_column(Boolean)

    __table_args__ = (
        UniqueConstraint("question_id", "participant_hash", name="uq_attempt_question_participant"),
        CheckConstraint(
            "selected_answer in ('A','B','C','D','E')",
            name="ck_attempt_selected_answer",
        ),
    )


class AuditLog(TimestampMixin, Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    actor: Mapped[str | None] = mapped_column(String(160), index=True)
    action: Mapped[str] = mapped_column(String(80), index=True)
    entity_type: Mapped[str] = mapped_column(String(80), index=True)
    entity_id: Mapped[str | None] = mapped_column(String(36), index=True)
    old_value: Mapped[dict | None] = mapped_column(JSON)
    new_value: Mapped[dict | None] = mapped_column(JSON)
    ip_address: Mapped[str | None] = mapped_column(String(64))
