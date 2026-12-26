"""Query construction and serialisation for questions."""

from __future__ import annotations

import random
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models.entities import (
    AnswerKey,
    Area,
    Competency,
    Discipline,
    ExamBooklet,
    Question,
    QuestionAlias,
    QuestionAlternative,
    QuestionAttempt,
    QuestionDiscipline,
    QuestionOccurrence,
    QuestionSkill,
    QuestionTopic,
    Skill,
    SourceDocument,
    Topic,
)
from app.schemas.v1 import (
    AlternativeOut,
    AnswerSourceErratumOut,
    AreaOut,
    AssetOut,
    ClassifiedDiscipline,
    ClassifiedSkill,
    ClassifiedTopic,
    DifficultyOut,
    OccurrenceOut,
    QuestionPublic,
    QuestionResponseStats,
    QuestionWithAnswer,
    SourceOut,
)

SORTABLE = {
    "year": Question.year,
    "created_at": Question.created_at,
    "updated_at": Question.updated_at,
    "quality": Question.data_quality_score,
}
MIN_DIFFICULTY_RESPONSES = 20

_ACCENTED = {"a": "áàâãäå", "c": "ç", "e": "éèêë", "i": "íìîï", "n": "ñ", "o": "óòôõö", "u": "úùûü"}
_PLAIN = str.maketrans({accented: plain for plain, letters in _ACCENTED.items() for accented in letters})


@dataclass
class QuestionFilters:
    year: int | None = None
    years: list[int] | None = None
    year_from: int | None = None
    year_to: int | None = None
    area: str | None = None
    discipline: str | None = None
    topic: str | None = None
    language: str | None = None
    languages: list[str] | None = None
    application: str | None = None
    exam_id: str | None = None
    booklet: str | None = None
    question_number: int | None = None
    day: int | None = None
    cancelled: bool | None = None
    has_image: bool | None = None
    has_source_text: bool | None = None
    difficulty: str | None = None
    skill: str | None = None
    disciplines: list[str] | None = None
    exclude_ids: list[str] | None = None
    search: str | None = None
    status: str | None = "published"
    include_unpublished: bool = False


def _fold(term: str) -> str:
    return unicodedata.normalize("NFC", term).lower().translate(_PLAIN)


def _mentions(column, term: str):
    """The text contains the term, whatever the case and the accents of either.

    Every letter is spelled out as the set of its forms ("[aáàâãäåAÁÀÂÃÄÅ]"), because
    SQLite only knows the case of ASCII letters. The rest of the term is literal.

    The LIKE changes no result. It leaves open every character that has other forms
    or a meaning of its own, and spares most texts the slower regular expression.
    """
    outline = pattern = ""
    for character in _fold(term):
        plain = character.isascii() and character.isalnum() and character not in _ACCENTED
        outline += character if plain else "_"
        if character.isalpha():
            forms = character + _ACCENTED.get(character, "")
            pattern += f"[{forms}{forms.upper()}]"
        else:
            pattern += re.escape(character)
    return and_(column.ilike(f"%{outline}%"), column.regexp_match(pattern))


def _response_counts() -> Select:
    """Responses and right answers per question, judged by the official key of today.

    ``QuestionAttempt.is_correct`` was decided by the key of the day of the answer,
    which a review may have corrected since. ``letter`` is null when there is no
    key to judge by.
    """
    return (
        select(
            QuestionAttempt.question_id.label("question_id"),
            func.count(QuestionAttempt.id).label("respondents"),
            func.sum(case((QuestionAttempt.selected_answer == AnswerKey.letter, 1), else_=0)).label(
                "correct_responses"
            ),
            func.max(AnswerKey.letter).label("letter"),
        )
        .join(Question, Question.id == QuestionAttempt.question_id)
        .outerjoin(
            AnswerKey,
            and_(
                AnswerKey.question_id == Question.id,
                AnswerKey.language == Question.language,
                AnswerKey.is_official.is_(True),
                Question.cancelled.is_(False),
            ),
        )
        .group_by(QuestionAttempt.question_id)
    )


def _printing_conditions(filters: QuestionFilters) -> list:
    """What the filters ask of the place where a question was printed."""
    conditions = []
    if filters.question_number is not None:
        conditions.append(QuestionOccurrence.number == filters.question_number)
    if filters.booklet:
        conditions.append(ExamBooklet.stable_key == filters.booklet)
    if filters.day is not None:
        conditions.append(ExamBooklet.day == filters.day)
    if filters.exam_id:
        conditions.append(ExamBooklet.exam_id == filters.exam_id)
    return conditions


def apply_filters(stmt: Select, filters: QuestionFilters) -> Select:
    conditions = []

    if filters.status and not filters.include_unpublished:
        conditions.append(Question.status == filters.status)

    if filters.year is not None:
        conditions.append(Question.year == filters.year)
    if filters.years:
        conditions.append(Question.year.in_(filters.years))
    if filters.year_from is not None:
        conditions.append(Question.year >= filters.year_from)
    if filters.year_to is not None:
        conditions.append(Question.year <= filters.year_to)

    if filters.language:
        conditions.append(Question.language == filters.language)
    if filters.languages:
        conditions.append(Question.language.in_(filters.languages))
    if filters.application:
        conditions.append(Question.application == filters.application)
    if filters.cancelled is not None:
        conditions.append(Question.cancelled.is_(filters.cancelled))

    for flag, column in (
        (filters.has_image, Question.has_image),
        (filters.has_source_text, Question.has_source_text),
    ):
        if flag is not None:
            conditions.append(column.is_(flag))

    if filters.difficulty:
        if filters.difficulty == "unknown":
            conditions.append(Question.difficulty == "unknown")
        else:
            attempts = (
                _response_counts()
                .where(AnswerKey.letter.is_not(None))
                .having(func.count(QuestionAttempt.id) >= MIN_DIFFICULTY_RESPONSES)
                .subquery()
            )
            observed_difficulty = case(
                (attempts.c.correct_responses * 100 < attempts.c.respondents * 25, "very_hard"),
                (attempts.c.correct_responses * 100 < attempts.c.respondents * 40, "hard"),
                (attempts.c.correct_responses * 100 < attempts.c.respondents * 60, "medium"),
                (attempts.c.correct_responses * 100 < attempts.c.respondents * 75, "easy"),
                else_="very_easy",
            )
            conditions.append(
                or_(
                    Question.difficulty == filters.difficulty,
                    Question.id.in_(select(attempts.c.question_id).where(observed_difficulty == filters.difficulty)),
                )
            )

    if filters.area:
        conditions.append(Question.area_id.in_(select(Area.id).where(Area.slug == filters.area)))

    if filters.discipline:
        conditions.append(
            Question.id.in_(
                select(QuestionDiscipline.question_id)
                .join(Discipline, Discipline.id == QuestionDiscipline.discipline_id)
                .where(Discipline.slug == filters.discipline)
            )
        )
    if filters.disciplines:
        conditions.append(
            Question.id.in_(
                select(QuestionDiscipline.question_id)
                .join(Discipline, Discipline.id == QuestionDiscipline.discipline_id)
                .where(Discipline.slug.in_(filters.disciplines))
            )
        )

    if filters.topic:
        topic_term = filters.topic.strip()
        conditions.append(
            or_(
                Question.id.in_(
                    select(QuestionTopic.question_id)
                    .join(Topic, Topic.id == QuestionTopic.topic_id)
                    .where(
                        or_(
                            func.lower(Topic.slug) == _fold(topic_term),
                            _mentions(Topic.name, topic_term),
                        )
                    )
                ),
                _mentions(Question.statement_plain_text, topic_term),
                _mentions(Question.support_text, topic_term),
                Question.id.in_(
                    select(QuestionAlternative.question_id).where(_mentions(QuestionAlternative.text_plain, topic_term))
                ),
            )
        )

    if filters.skill:
        skill_term = filters.skill.replace(" ", "").lower()
        conditions.append(
            Question.id.in_(
                select(QuestionSkill.question_id)
                .join(Skill, Skill.id == QuestionSkill.skill_id)
                .outerjoin(Competency, Competency.id == Skill.competency_id)
                .where(
                    or_(
                        func.lower(Skill.code) == skill_term,
                        func.lower(Skill.code + func.coalesce(Competency.code, "")) == skill_term,
                    )
                )
            )
        )

    printing_conditions = _printing_conditions(filters)
    if printing_conditions:
        sub = (
            select(QuestionOccurrence.question_id)
            .join(ExamBooklet, ExamBooklet.id == QuestionOccurrence.booklet_id)
            .where(and_(*printing_conditions))
        )
        conditions.append(Question.id.in_(sub))

    if filters.search:
        conditions.append(
            or_(
                _mentions(Question.statement_plain_text, filters.search),
                Question.id.in_(
                    select(QuestionAlternative.question_id).where(
                        _mentions(QuestionAlternative.text_plain, filters.search)
                    )
                ),
            )
        )

    if filters.exclude_ids:
        conditions.append(Question.id.not_in(filters.exclude_ids))

    if conditions:
        stmt = stmt.where(and_(*conditions))
    return stmt


def current_ids(session: Session, question_ids: Iterable[str]) -> dict[str, str]:
    """The id each question answers to today, by the id asked for.

    The copies of a question were joined and their ids kept as aliases. An id that
    is no alias maps to itself, whether or not there is a question behind it.
    """
    asked = set(question_ids)
    joined = session.execute(
        select(QuestionAlias.old_id, QuestionAlias.question_id).where(QuestionAlias.old_id.in_(asked))
    ).all()
    return {question_id: question_id for question_id in asked} | dict(joined)


def current_id(session: Session, question_id: str) -> str:
    return current_ids(session, [question_id])[question_id]


def build_query(filters: QuestionFilters, *, sort: str = "year", order: str = "desc") -> Select:
    stmt = select(Question)
    stmt = apply_filters(stmt, filters)
    column = SORTABLE.get(sort, Question.year)
    stmt = stmt.order_by(column.desc() if order == "desc" else column.asc())
    if filters.booklet or filters.exam_id:
        # In the order of the paper. The first row of each question is the printing
        # ``shown_occurrence`` picks, so the list follows the numbers it shows.
        day = func.coalesce(ExamBooklet.day, 0)
        printings = (
            select(
                QuestionOccurrence.question_id,
                QuestionOccurrence.number,
                day.label("day"),
                func.row_number()
                .over(
                    partition_by=QuestionOccurrence.question_id,
                    order_by=(
                        day,
                        func.coalesce(ExamBooklet.booklet_number, 0),
                        ExamBooklet.stable_key,
                        QuestionOccurrence.number,
                    ),
                )
                .label("position"),
            )
            .join(ExamBooklet, ExamBooklet.id == QuestionOccurrence.booklet_id)
            .where(and_(*_printing_conditions(filters)))
            .subquery()
        )
        stmt = stmt.join(printings, and_(printings.c.question_id == Question.id, printings.c.position == 1)).order_by(
            printings.c.day, printings.c.number, Question.language
        )
    return stmt.order_by(Question.id)


def count_questions(session: Session, filters: QuestionFilters) -> int:
    stmt = apply_filters(select(func.count(Question.id)), filters)
    return int(session.scalar(stmt) or 0)


def load_full(session: Session, stmt: Select) -> list[Question]:
    stmt = stmt.options(
        selectinload(Question.alternatives),
        selectinload(Question.assets),
        selectinload(Question.answer_keys).selectinload(AnswerKey.source_document),
        selectinload(Question.occurrences).selectinload(QuestionOccurrence.booklet),
    )
    return list(session.scalars(stmt).unique())


def load_in_order(session: Session, question_ids: list[str]) -> list[Question]:
    if not question_ids:
        return []
    found = {q.id: q for q in load_full(session, select(Question).where(Question.id.in_(question_ids)))}
    return [found[question_id] for question_id in question_ids if question_id in found]


def questions_page(
    session: Session, filters: QuestionFilters, *, offset: int, limit: int, sort: str = "year", order: str = "desc"
) -> tuple[list[Question], int]:
    """One page of the matching questions and how many match in all.

    The ids are read once and both answers taken from them, because a text search
    reads every statement and a second query for the total would do it again.
    """
    ids = list(session.scalars(build_query(filters, sort=sort, order=order).with_only_columns(Question.id)))
    return load_in_order(session, ids[offset : offset + limit]), len(ids)


def random_questions(
    session: Session, filters: QuestionFilters, limit: int, *, seed: int | None = None
) -> list[Question]:
    """Sample without ``ORDER BY RANDOM()``.

    Random ordering forces the database to sort the whole matching set. Instead
    the matching ids are fetched once (a narrow, index-friendly read) and the
    sample is drawn in the application, so cost scales with the filter size
    rather than with the table.
    """
    # Without an order the database may answer in another one, and the seed would not repeat.
    ids = list(session.scalars(apply_filters(select(Question.id), filters).order_by(Question.id)))
    if not ids:
        return []
    rng = random.Random(seed)
    chosen = rng.sample(ids, k=min(limit, len(ids)))
    questions = load_full(session, select(Question).where(Question.id.in_(chosen)))
    position = {qid: index for index, qid in enumerate(chosen)}
    questions.sort(key=lambda q: position.get(q.id, 0))
    return questions


def _observed_difficulty(correct_percentage: float | None, respondents: int) -> str | None:
    if correct_percentage is None or respondents < MIN_DIFFICULTY_RESPONSES:
        return None
    if correct_percentage < 25:
        return "very_hard"
    if correct_percentage < 40:
        return "hard"
    if correct_percentage < 60:
        return "medium"
    if correct_percentage < 75:
        return "easy"
    return "very_easy"


def _response_stats(session: Session, question_ids: list[str]) -> dict[str, QuestionResponseStats]:
    stats = {}
    for question_id, respondents, correct, letter in session.execute(
        _response_counts().where(QuestionAttempt.question_id.in_(question_ids))
    ):
        percentage = round(correct * 100 / respondents, 1) if letter else None
        stats[question_id] = QuestionResponseStats(
            respondents=respondents,
            correct_responses=correct,
            correct_percentage=percentage,
            observed_difficulty=_observed_difficulty(percentage, respondents),
        )
    return stats


def response_stats_for(session: Session, question_id: str) -> QuestionResponseStats:
    return _response_stats(session, [question_id]).get(question_id, QuestionResponseStats())


# -- serialisation --------------------------------------------------------


@dataclass
class SerializationContext:
    """Batch-loaded lookups shared by a page of questions.

    Serialising a question needs its area, disciplines, topics and source
    document. Fetching those per question turns one page into hundreds of
    round-trips (measured: ~5 queries per question, 256 for a page of 50).
    Building the lookups once collapses that to a small constant.
    """

    areas: dict[str, Area] = field(default_factory=dict)
    disciplines: dict[str, list[ClassifiedDiscipline]] = field(default_factory=dict)
    topics: dict[str, list[ClassifiedTopic]] = field(default_factory=dict)
    skills: dict[str, list[ClassifiedSkill]] = field(default_factory=dict)
    documents: dict[str, SourceDocument] = field(default_factory=dict)
    response_stats: dict[str, QuestionResponseStats] = field(default_factory=dict)

    @classmethod
    def build(cls, session: Session, questions: list[Question]) -> SerializationContext:
        context = cls()
        if not questions:
            return context

        question_ids = [q.id for q in questions]

        area_ids = {q.area_id for q in questions if q.area_id}
        if area_ids:
            context.areas = {area.id: area for area in session.scalars(select(Area).where(Area.id.in_(area_ids)))}

        document_ids = {
            occurrence.source_document_id
            for question in questions
            for occurrence in question.occurrences
            if occurrence.source_document_id
        }
        if document_ids:
            context.documents = {
                document.id: document
                for document in session.scalars(
                    select(SourceDocument)
                    .where(SourceDocument.id.in_(document_ids))
                    .options(selectinload(SourceDocument.source))
                )
            }

        for link, discipline in session.execute(
            select(QuestionDiscipline, Discipline)
            .join(Discipline, Discipline.id == QuestionDiscipline.discipline_id)
            .where(QuestionDiscipline.question_id.in_(question_ids))
        ).all():
            context.disciplines.setdefault(link.question_id, []).append(
                ClassifiedDiscipline(
                    id=discipline.id,
                    name=discipline.name,
                    slug=discipline.slug,
                    area_id=discipline.area_id,
                    classification_method=link.classification_method,
                    confidence_score=link.confidence_score,
                    verified=link.verified,
                    source_document_id=link.source_document_id,
                    source_page=link.source_page,
                    verified_by=link.verified_by,
                    verified_at=link.verified_at,
                )
            )

        for link, topic in session.execute(
            select(QuestionTopic, Topic)
            .join(Topic, Topic.id == QuestionTopic.topic_id)
            .where(QuestionTopic.question_id.in_(question_ids))
        ).all():
            context.topics.setdefault(link.question_id, []).append(
                ClassifiedTopic(
                    id=topic.id,
                    name=topic.name,
                    slug=topic.slug,
                    relevance=link.relevance,
                    classification_method=link.classification_method,
                    confidence_score=link.confidence_score,
                    verified=link.verified,
                    source_document_id=link.source_document_id,
                    source_page=link.source_page,
                    verified_by=link.verified_by,
                    verified_at=link.verified_at,
                )
            )

        for link, skill, competency in session.execute(
            select(QuestionSkill, Skill, Competency)
            .join(Skill, Skill.id == QuestionSkill.skill_id)
            .outerjoin(Competency, Competency.id == Skill.competency_id)
            .where(QuestionSkill.question_id.in_(question_ids))
        ).all():
            context.skills.setdefault(link.question_id, []).append(
                ClassifiedSkill(
                    id=skill.id,
                    code=skill.code,
                    competency_code=competency.code if competency else None,
                    description=skill.description,
                    classification_method=link.classification_method,
                    confidence_score=link.confidence_score,
                    is_official=link.is_official,
                    verified=link.verified,
                    source_document_id=link.source_document_id,
                    source_page=link.source_page,
                    verified_by=link.verified_by,
                    verified_at=link.verified_at,
                )
            )

        context.response_stats = _response_stats(session, question_ids)
        return context


def occurrences_in_order(question: Question) -> list[QuestionOccurrence]:
    """Where the question was printed, first day and first booklet first."""
    return sorted(
        question.occurrences,
        key=lambda o: (o.booklet.day or 0, o.booklet.booklet_number or 0, o.booklet.stable_key, o.number),
    )


def shown_occurrence(question: Question, filters: QuestionFilters | None = None) -> QuestionOccurrence | None:
    """The printing that gives a question the number and the source it is shown with.

    The first one that matches what was asked: who asks for the yellow booklet gets
    its number, not the one of the blue booklet.
    """
    asked = filters or QuestionFilters()
    return next(
        (
            occurrence
            for occurrence in occurrences_in_order(question)
            if asked.question_number in (None, occurrence.number)
            and (not asked.booklet or asked.booklet == occurrence.booklet.stable_key)
            and asked.day in (None, occurrence.booklet.day)
            and (not asked.exam_id or asked.exam_id == occurrence.booklet.exam_id)
        ),
        None,
    )


def _occurrence_out(question: Question) -> list[OccurrenceOut]:
    out = []
    for occurrence in occurrences_in_order(question):
        booklet = occurrence.booklet
        out.append(
            OccurrenceOut(
                booklet_id=occurrence.booklet_id,
                booklet_stable_key=booklet.stable_key if booklet else None,
                booklet_color=booklet.color if booklet else None,
                day=booklet.day if booklet else None,
                number=occurrence.number,
                page=occurrence.page,
            )
        )
    return out


def _source_out(
    context: SerializationContext, question: Question, occurrence: QuestionOccurrence | None
) -> SourceOut | None:
    if occurrence is None or not occurrence.source_document_id:
        return None
    document = context.documents.get(occurrence.source_document_id)
    if document is None:
        return None
    organisation = document.source.organization if document.source else "INEP"
    return SourceOut(
        organization=organisation,
        type="official_pdf",
        url=document.url,
        source_page_url=document.source_page_url,
        original_filename=document.original_filename,
        document_sha256=document.sha256,
        page=occurrence.page,
        retrieved_at=document.retrieved_at,
        is_official=document.source.is_official if document.source else True,
        license_note=document.license_note,
        redistributable=document.redistributable,
        text_recovery=question.text_recovery,
    )


def serialize_question(
    session: Session,
    question: Question,
    *,
    include_answer: bool = False,
    language: str | None = None,
    context: SerializationContext | None = None,
    filters: QuestionFilters | None = None,
) -> QuestionPublic | QuestionWithAnswer:
    """Serialise one question.

    ``context`` carries batch-loaded lookups. When omitted it is built for this
    question alone, which keeps single-question endpoints simple; list
    endpoints must pass a shared context (see :func:`serialize_questions`).
    ``filters`` are the ones the question was found with (see :func:`shown_occurrence`).
    """
    if context is None:
        context = SerializationContext.build(session, [question])
    area = context.areas.get(question.area_id) if question.area_id else None
    shown = shown_occurrence(question, filters)
    asset_urls = {asset.id: asset.file_url for asset in question.assets}

    payload = {
        "id": question.id,
        "year": question.year,
        "application": question.application,
        "number": shown.number if shown else None,
        "language": question.language,
        "area": AreaOut.model_validate(area) if area else None,
        "disciplines": context.disciplines.get(question.id, []),
        "topics": context.topics.get(question.id, []),
        "skills": context.skills.get(question.id, []),
        "response_stats": context.response_stats.get(question.id, QuestionResponseStats()),
        "statement": question.statement_plain_text,
        "statement_html": question.statement_html,
        "statement_markdown": question.statement_markdown,
        "support_text": question.support_text,
        "alternatives": [
            AlternativeOut(
                letter=a.letter,
                text=a.text_plain,
                image_url=asset_urls.get(a.asset_id) if a.asset_id else None,
            )
            for a in sorted(question.alternatives, key=lambda a: a.letter)
        ],
        "assets": [
            AssetOut(
                id=a.id,
                asset_type=a.asset_type,
                url=a.file_url,
                mime_type=a.mime_type,
                width=a.width,
                height=a.height,
                alt_text=a.alt_text,
                alt_text_generated_by_ai=a.alt_text_generated_by_ai,
                caption=a.caption,
                source_page=a.source_page,
                hash=a.hash,
                render_note=a.render_note,
            )
            for a in sorted(question.assets, key=lambda a: a.position)
        ],
        "cancelled": question.cancelled,
        "difficulty": DifficultyOut(
            value=question.difficulty,
            source=question.difficulty_source,
            confidence=question.difficulty_confidence,
            # Difficulty is only official when it came from a published source.
            is_official=question.difficulty_source == "official",
        ),
        "has_image": question.has_image,
        "has_source_text": question.has_source_text,
        "status": question.status,
        "data_quality_score": question.data_quality_score,
        "extraction_confidence": question.extraction_confidence,
        "occurrences": _occurrence_out(question),
        "source": _source_out(context, question, shown),
        "created_at": question.created_at,
        "updated_at": question.updated_at,
    }

    if not include_answer:
        return QuestionPublic(**payload)

    # A cancelled question has no correct answer, whatever the key document
    # printed before it was annulled. Serving one would tell the caller that a
    # letter is right when INEP has ruled that none is.
    if question.cancelled:
        return QuestionWithAnswer(
            **payload,
            correct_answer=None,
            answer_is_official=None,
            answer_source_page=None,
            answer_source_erratum=None,
        )

    target_language = language or question.language
    answer = next(
        (a for a in question.answer_keys if a.language == target_language and a.is_official and a.letter is not None),
        None,
    )
    return QuestionWithAnswer(
        **payload,
        correct_answer=answer.letter if answer else None,
        answer_is_official=answer.is_official if answer else None,
        answer_source_page=answer.source_page if answer else None,
        answer_source_erratum=_erratum_out(answer.source_document if answer else None),
    )


def _erratum_out(document: SourceDocument | None) -> AnswerSourceErratumOut | None:
    """Say when the key came from an erratum, not from the link the page publishes."""
    if document is None or not document.erratum:
        return None
    return AnswerSourceErratumOut(
        published_url=document.erratum.get("published_url"),
        corrected_url=document.erratum.get("corrected_url") or document.url,
        reason=document.erratum.get("reason"),
    )


def serialize_questions(
    session: Session,
    questions: list[Question],
    *,
    include_answer: bool = False,
    language: str | None = None,
    filters: QuestionFilters | None = None,
) -> list[QuestionPublic | QuestionWithAnswer]:
    """Serialise a page of questions with a single shared context."""
    context = SerializationContext.build(session, questions)
    return [
        serialize_question(
            session, q, include_answer=include_answer, language=language, context=context, filters=filters
        )
        for q in questions
    ]
