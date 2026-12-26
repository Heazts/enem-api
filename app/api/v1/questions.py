"""Question endpoints."""

from __future__ import annotations

import hashlib
from collections import Counter

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.v1.deps import (
    ApiError,
    CountedRoute,
    PageParams,
    answer_access,
    current_api_key,
    not_found,
    paginate,
    pagination_params,
)
from app.database.session import get_db
from app.models.entities import (
    AnswerKey,
    ApiKey,
    Area,
    Exam,
    Question,
    QuestionAttempt,
    QuestionReport,
    SourceDocument,
)
from app.schemas.v1 import (
    CountOut,
    Envelope,
    FacetBucket,
    FacetsOut,
    QuestionAttemptOut,
    QuestionAttemptRequest,
    QuestionPublic,
    QuestionReportOut,
    QuestionReportRequest,
    QuestionWithAnswer,
    SourceOut,
)
from app.services.questions import (
    QuestionFilters,
    apply_filters,
    count_questions,
    current_id,
    load_full,
    questions_page,
    random_questions,
    response_stats_for,
    serialize_question,
    serialize_questions,
    shown_occurrence,
)

router = APIRouter(prefix="/questions", tags=["questions"], route_class=CountedRoute)


def filter_params(
    year: int | None = Query(None, ge=1998, le=2100),
    years: str | None = Query(
        None,
        pattern=r"^(199[89]|20\d{2}|2100)(,(199[89]|20\d{2}|2100))*$",
        description="Comma separated list, e.g. 2019,2020",
    ),
    year_from: int | None = Query(None, alias="year_from", ge=1998, le=2100),
    year_to: int | None = Query(None, alias="year_to", ge=1998, le=2100),
    area: str | None = Query(None, description="Area slug, e.g. matematica"),
    discipline: str | None = None,
    topic: str | None = Query(None, min_length=2, max_length=100),
    language: str | None = Query(None, description="pt-BR, en or es"),
    application: str | None = None,
    exam: str | None = Query(None, description="Exam id"),
    booklet: str | None = Query(None, description="Booklet stable key"),
    question_number: int | None = Query(None, ge=1, le=250),
    day: int | None = Query(None, ge=1, le=2),
    cancelled: bool | None = None,
    has_image: bool | None = None,
    has_source_text: bool | None = Query(None, description='The text contains "Disponível em"'),
    difficulty: str | None = Query(None, pattern="^(very_easy|easy|medium|hard|very_hard|unknown)$"),
    search: str | None = Query(None, min_length=2, max_length=200, description="Case and accents do not matter"),
    skill: str | None = Query(None, max_length=20, description="Official skill, e.g. H1C6"),
    include_unpublished: bool = Query(False, description="Include questions that have not passed validation"),
) -> QuestionFilters:
    parsed_years = None
    if years:
        parsed_years = [int(y) for y in years.split(",")]
    return QuestionFilters(
        year=year,
        years=parsed_years,
        year_from=year_from,
        year_to=year_to,
        area=area,
        discipline=discipline,
        topic=topic,
        language=language,
        application=application,
        exam_id=exam,
        booklet=booklet,
        question_number=question_number,
        day=day,
        cancelled=cancelled,
        has_image=has_image,
        has_source_text=has_source_text,
        difficulty=difficulty,
        skill=skill,
        search=search,
        include_unpublished=include_unpublished,
    )


@router.get("", response_model=Envelope[list[QuestionPublic | QuestionWithAnswer]])
def list_questions(
    filters: QuestionFilters = Depends(filter_params),
    page_params: PageParams = Depends(pagination_params),
    sort: str = Query("year", pattern="^(year|created_at|updated_at|quality)$"),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    include_answer: bool = Depends(answer_access),
    db: Session = Depends(get_db),
):
    questions, total = questions_page(
        db, filters, offset=page_params.offset, limit=page_params.limit, sort=sort, order=order
    )
    data = serialize_questions(db, questions, include_answer=include_answer, filters=filters)
    return paginate(data, page_params, total)


@router.get("/count", response_model=Envelope[CountOut])
def count(filters: QuestionFilters = Depends(filter_params), db: Session = Depends(get_db)):
    return Envelope(data=CountOut(count=count_questions(db, filters)))


@router.get("/facets", response_model=Envelope[FacetsOut])
def facets(filters: QuestionFilters = Depends(filter_params), db: Session = Depends(get_db)):
    """Counts per filter value, for building filter UIs without empty options."""
    columns = (
        Question.year,
        Question.application,
        Question.area_id,
        Question.language,
        Question.difficulty,
        Question.status,
    )
    # A single query for all of them: a text search reads every statement, and
    # one query per column would have an anonymous caller pay for six readings.
    combinations = db.execute(
        apply_filters(select(*columns, func.count(Question.id)).group_by(*columns), filters)
    ).all()
    totals = {column.key: Counter() for column in columns}
    for *values, count in combinations:
        for column, value in zip(columns, values, strict=True):
            totals[column.key][value] += count

    def counted(column) -> list[tuple]:
        return sorted((value, total) for value, total in totals[column.key].items() if value is not None)

    def bucket(column, labels: dict | None = None) -> list[FacetBucket]:
        return [
            FacetBucket(key=str(value), label=(labels or {}).get(value), count=total)
            for value, total in counted(column)
        ]

    area_names = dict(db.execute(select(Area.id, Area.name)).all())
    area_slugs = dict(db.execute(select(Area.id, Area.slug)).all())

    return Envelope(
        data=FacetsOut(
            years=bucket(Question.year),
            applications=bucket(
                Question.application,
                {
                    # An application the page names in its own section heading
                    # ("Aplicação BELÉM, ANANINDEUA E MARITUBA") keeps the label
                    # its exam was catalogued with.
                    **dict(
                        db.execute(
                            select(Exam.application, Exam.application_label).where(Exam.application_label.is_not(None))
                        ).all()
                    ),
                    "regular": "Aplicação regular",
                    "ppl": "Pessoas privadas de liberdade (PPL)",
                    "reaplicacao": "Reaplicação",
                    "reaplicacao_ppl": "Reaplicação PPL",
                    "segunda_aplicacao": "Segunda aplicação",
                    "digital": "Aplicação digital",
                },
            ),
            areas=[
                FacetBucket(
                    key=area_slugs.get(area_id, "unknown"),
                    label=area_names.get(area_id),
                    count=total,
                )
                for area_id, total in counted(Question.area_id)
            ],
            languages=bucket(Question.language),
            difficulty=bucket(Question.difficulty),
            status=bucket(Question.status),
        )
    )


@router.get("/random", response_model=Envelope[list[QuestionPublic | QuestionWithAnswer]])
def random_question(
    filters: QuestionFilters = Depends(filter_params),
    limit: int = Query(1, ge=1, le=90),
    seed: int | None = Query(None, ge=-(2**63), lt=2**63, description="Set for a reproducible sample"),
    include_answer: bool = Depends(answer_access),
    db: Session = Depends(get_db),
):
    questions = random_questions(db, filters, limit, seed=seed)
    return Envelope(data=serialize_questions(db, questions, include_answer=include_answer, filters=filters))


@router.get("/{question_id}", response_model=Envelope[QuestionPublic | QuestionWithAnswer])
def get_question(
    question_id: str,
    include_answer: bool = Depends(answer_access),
    language: str | None = Query(None, description="Answer language for the foreign language block"),
    db: Session = Depends(get_db),
):
    stmt = select(Question).where(Question.id == current_id(db, question_id))
    found = load_full(db, stmt)
    if not found:
        raise not_found("question", question_id)
    return Envelope(data=serialize_question(db, found[0], include_answer=include_answer, language=language))


def _grading_access(api_key: ApiKey | None = Depends(current_api_key)) -> None:
    """Saying whether a letter is right gives the answer away in five tries at most."""
    answer_access(include_answer=True, api_key=api_key)


@router.post(
    "/{question_id}/responses",
    response_model=Envelope[QuestionAttemptOut],
    dependencies=[Depends(_grading_access)],
)
def submit_question_response(
    question_id: str,
    payload: QuestionAttemptRequest,
    db: Session = Depends(get_db),
):
    question_id = current_id(db, question_id)
    question = db.get(Question, question_id)
    if question is None:
        raise not_found("question", question_id)
    if question.cancelled:
        raise ApiError(409, "QUESTION_CANCELLED", "Anulada questions are not graded")

    answer = db.scalar(
        select(AnswerKey)
        .where(
            AnswerKey.question_id == question_id,
            AnswerKey.language == question.language,
            AnswerKey.is_official.is_(True),
            AnswerKey.letter.is_not(None),
        )
        .limit(1)
    )
    if answer is None:
        raise ApiError(409, "ANSWER_KEY_UNAVAILABLE", "No official answer key is available")

    participant_hash = hashlib.sha256(payload.participant_id.bytes).hexdigest()
    is_correct = payload.selected_answer == answer.letter
    attempt = db.scalar(
        select(QuestionAttempt).where(
            QuestionAttempt.question_id == question_id,
            QuestionAttempt.participant_hash == participant_hash,
        )
    )
    if attempt is None:
        attempt = QuestionAttempt(
            question_id=question_id,
            participant_hash=participant_hash,
            selected_answer=payload.selected_answer,
            is_correct=is_correct,
        )
        db.add(attempt)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            attempt = db.scalar(
                select(QuestionAttempt).where(
                    QuestionAttempt.question_id == question_id,
                    QuestionAttempt.participant_hash == participant_hash,
                )
            )
            if attempt is None:
                raise
            attempt.selected_answer = payload.selected_answer
            attempt.is_correct = is_correct
            db.commit()
    else:
        attempt.selected_answer = payload.selected_answer
        attempt.is_correct = is_correct
        db.commit()

    stats = response_stats_for(db, question_id)
    return Envelope(
        data=QuestionAttemptOut(
            question_id=question_id,
            is_correct=is_correct,
            **stats.model_dump(),
        )
    )


@router.post("/{question_id}/reports", response_model=Envelope[QuestionReportOut])
def report_question(
    question_id: str,
    payload: QuestionReportRequest,
    db: Session = Depends(get_db),
):
    question_id = current_id(db, question_id)
    if db.get(Question, question_id) is None:
        raise not_found("question", question_id)
    report = QuestionReport(
        question_id=question_id,
        category=payload.category,
        description=payload.description.strip(),
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return Envelope(
        data=QuestionReportOut(
            id=report.id,
            question_id=report.question_id,
            category=report.category,
            status=report.status,
        )
    )


@router.get("/{question_id}/source", response_model=Envelope[SourceOut])
def question_source(question_id: str, db: Session = Depends(get_db)):
    """Full provenance chain for one question."""
    question = db.get(Question, current_id(db, question_id))
    if question is None:
        raise not_found("question", question_id)

    occurrence = shown_occurrence(question)
    if occurrence is None or occurrence.source_document_id is None:
        raise not_found("source", question_id)

    document = db.get(SourceDocument, occurrence.source_document_id)
    if document is None:
        raise not_found("source_document", occurrence.source_document_id)

    return Envelope(
        data=SourceOut(
            organization=document.source.organization if document.source else "INEP",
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
        ),
        meta={
            "api_version": "v1",
            "chain": [
                {"level": "question", "id": question.id},
                {"level": "occurrence", "number": occurrence.number, "page": occurrence.page},
                {"level": "booklet", "id": occurrence.booklet_id},
                {"level": "document", "sha256": document.sha256, "url": document.url},
                {"level": "organization", "name": document.source.organization if document.source else "INEP"},
            ],
        },
    )
