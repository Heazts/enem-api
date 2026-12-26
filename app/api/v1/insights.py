"""Statistics, dataset version, search, simulations and export."""

from __future__ import annotations

import csv
import io
import json
import random
from collections.abc import Iterator
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.api.v1.deps import (
    ApiError,
    CountedRoute,
    PageParams,
    answer_access,
    charge_extra,
    current_api_key,
    not_found,
    paginate,
    pagination_params,
)
from app.database.session import get_db
from app.models.entities import AnswerKey, ApiKey, Area, Question, QuestionOccurrence, SourceDocument
from app.schemas.v1 import (
    DatasetOut,
    Envelope,
    QuestionPublic,
    QuestionWithAnswer,
    SimulationGradeItem,
    SimulationGradeRequest,
    SimulationOut,
    SimulationRequest,
    StatsOut,
)
from app.services.questions import (
    QuestionFilters,
    apply_filters,
    build_query,
    current_ids,
    load_full,
    load_in_order,
    questions_page,
    random_questions,
    serialize_questions,
)

router = APIRouter(tags=["insights"], route_class=CountedRoute)


def _stats(db: Session) -> dict:
    from importer.integrity import dataset_stats

    return dataset_stats(db)


@router.get("/stats", response_model=Envelope[StatsOut])
def stats(db: Session = Depends(get_db)):
    """Every figure is computed from the database at request time."""
    payload = _stats(db)
    return Envelope(
        data=StatsOut(
            total_questions=payload["total_questions"],
            published_questions=payload["published_questions"],
            total_exams=payload["total_exams"],
            total_booklets=payload["total_booklets"],
            total_assets=payload["total_assets"],
            source_documents=payload["source_documents"],
            years_available=payload["years_available"],
            questions_by_year=payload["questions_by_year"],
            questions_by_area=payload["questions_by_area"],
            questions_by_language=payload["questions_by_language"],
            questions_by_status=payload["questions_by_status"],
        )
    )


@router.get("/stats/years", response_model=Envelope[dict])
def stats_years(db: Session = Depends(get_db)):
    return Envelope(data=_stats(db)["questions_by_year"])


@router.get("/stats/areas", response_model=Envelope[dict])
def stats_areas(db: Session = Depends(get_db)):
    return Envelope(data=_stats(db)["questions_by_area"])


@router.get("/dataset", response_model=Envelope[DatasetOut])
def dataset(db: Session = Depends(get_db)):
    payload = _stats(db)
    last_updated = db.scalar(select(func.max(Question.updated_at)))
    generated = last_updated or datetime.now(timezone.utc)
    version = f"{generated.year}.{generated.month:02d}.{payload['total_questions']}"
    return Envelope(
        data=DatasetOut(
            version=version,
            questions=payload["total_questions"],
            published_questions=payload["published_questions"],
            source_documents=payload["source_documents"],
            exams=payload["total_exams"],
            years_available=payload["years_available"],
            last_updated_at=last_updated,
        )
    )


@router.get("/search", response_model=Envelope[list[QuestionPublic | QuestionWithAnswer]])
def search(
    q: str = Query(..., min_length=2, max_length=200, description="Full text query"),
    year: int | None = Query(None, ge=1998, le=2100),
    area: str | None = None,
    page_params: PageParams = Depends(pagination_params),
    include_answer: bool = Depends(answer_access),
    db: Session = Depends(get_db),
):
    filters = QuestionFilters(search=q, year=year, area=area)
    questions, total = questions_page(db, filters, offset=page_params.offset, limit=page_params.limit)
    data = serialize_questions(db, questions, include_answer=include_answer)
    envelope = paginate(data, page_params, total)
    envelope.meta["query"] = q
    return envelope


def _spread_over_areas(
    db: Session, filters: QuestionFilters, areas: list[str], limit: int, seed: int
) -> list[Question]:
    """Draw an equal share from each area; one that runs short leaves its places to the others."""
    pools: dict[str, list[str]] = {area: [] for area in areas}
    matching = apply_filters(select(Area.slug, Question.id).join(Area, Area.id == Question.area_id), filters)
    for area, question_id in db.execute(matching.where(Area.slug.in_(areas)).order_by(Question.id)):
        pools[area].append(question_id)

    shares = dict.fromkeys(areas, 0)
    for _ in range(min(limit, sum(map(len, pools.values())))):
        smallest = min((area for area in areas if shares[area] < len(pools[area])), key=shares.get)
        shares[smallest] += 1

    rng = random.Random(seed)
    chosen = [question_id for area in areas for question_id in rng.sample(pools[area], shares[area])]
    by_id = {question.id: question for question in load_full(db, select(Question).where(Question.id.in_(chosen)))}
    return [by_id[question_id] for question_id in chosen]


@router.post("/simulations", response_model=Envelope[SimulationOut])
def create_simulation(
    payload: SimulationRequest,
    include_answer: bool = Depends(answer_access),
    db: Session = Depends(get_db),
):
    """Build a randomised question set from the real catalogue."""
    seed = payload.seed if payload.seed is not None else random.randrange(1, 2**31)
    filters = QuestionFilters(
        years=payload.years,
        languages=payload.languages,
        disciplines=payload.disciplines,
        exclude_ids=list(current_ids(db, payload.exclude_ids or []).values()),
    )
    if payload.areas:
        collected = _spread_over_areas(db, filters, payload.areas, payload.questions, seed)
    else:
        collected = random_questions(db, filters, payload.questions, seed=seed)

    return Envelope(
        data=SimulationOut(
            requested=payload.questions,
            returned=len(collected),
            seed=seed,
            questions=serialize_questions(db, collected, include_answer=include_answer),
        )
    )


@router.post(
    "/simulations/grade",
    response_model=Envelope[list[SimulationGradeItem]],
)
def grade_simulation(
    payload: SimulationGradeRequest,
    include_answer: bool = Depends(answer_access),
    db: Session = Depends(get_db),
):
    """Grade a submitted simulation with one compact, answer-gated request."""
    if not include_answer:
        raise ApiError(
            400,
            "ANSWER_ACCESS_REQUIRED",
            "Set include_answer=true to grade a simulation",
        )

    selected = {answer.question_id: answer.selected_answer for answer in payload.answers}
    current = current_ids(db, selected)
    rows = db.execute(
        select(
            Question.id,
            Question.cancelled,
            AnswerKey.letter,
            AnswerKey.source_page,
        )
        .outerjoin(
            AnswerKey,
            and_(
                AnswerKey.question_id == Question.id,
                AnswerKey.language == Question.language,
                AnswerKey.is_official.is_(True),
                AnswerKey.letter.is_not(None),
            ),
        )
        .where(Question.id.in_(set(current.values())))
    ).all()
    by_id = {question_id: (cancelled, letter, page) for question_id, cancelled, letter, page in rows}
    missing = [question_id for question_id in selected if current[question_id] not in by_id]
    if missing:
        raise not_found("question", missing[0])

    graded = []
    for question_id, selected_answer in selected.items():
        cancelled, official_answer, source_page = by_id[current[question_id]]
        correct_answer = None if cancelled else official_answer
        graded.append(
            SimulationGradeItem(
                # As it was sent, so the caller can match it with its own answer.
                question_id=question_id,
                selected_answer=selected_answer,
                correct_answer=correct_answer,
                is_correct=(selected_answer == correct_answer if correct_answer is not None else None),
                answer_is_official=True if correct_answer is not None else None,
                answer_source_page=source_page if correct_answer is not None else None,
            )
        )
    return Envelope(data=graded)


EXPORT_BATCH = 100


def _export_rows(db: Session, question_ids: list[str], include_answer: bool) -> Iterator[dict]:
    """The exported questions, loaded a few at a time: 7 000 at once took 400 MB of memory."""
    for start in range(0, len(question_ids), EXPORT_BATCH):
        questions = load_in_order(db, question_ids[start : start + EXPORT_BATCH])
        rows = [
            item.model_dump(mode="json") for item in serialize_questions(db, questions, include_answer=include_answer)
        ]
        # Gives the connection back, so that a slow reader does not keep it from the others.
        db.close()
        yield from rows


@router.get("/export/questions")
def export_questions(
    request: Request,
    format: str = Query("jsonl", pattern="^(json|jsonl|csv)$"),
    year: int | None = Query(None, ge=1998, le=2100),
    area: str | None = None,
    limit: int = Query(1000, ge=1, le=10000),
    include_answer: bool = Depends(answer_access),
    api_key: ApiKey | None = Depends(current_api_key),
    db: Session = Depends(get_db),
):
    """Stream an export of questions the licence allows redistributing.

    It counts in the rate limit as reading the same questions in pages of 100 would.
    """
    filters = QuestionFilters(year=year, area=area)
    redistributable_questions = (
        select(QuestionOccurrence.question_id)
        .join(SourceDocument, SourceDocument.id == QuestionOccurrence.source_document_id)
        .where(SourceDocument.redistributable.is_(True))
    )
    stmt = build_query(filters).where(Question.id.in_(redistributable_questions)).limit(limit)
    question_ids = list(db.scalars(stmt.with_only_columns(Question.id)))
    if len(question_ids) > EXPORT_BATCH:
        charge_extra(request, api_key, (len(question_ids) - 1) // EXPORT_BATCH)
    rows = _export_rows(db, question_ids, include_answer)

    if format == "jsonl":

        def stream_jsonl():
            for row in rows:
                yield json.dumps(row, ensure_ascii=False) + "\n"

        return StreamingResponse(stream_jsonl(), media_type="application/x-ndjson")

    if format == "csv":

        def stream_csv():
            buffer = io.StringIO()
            fields = ["id", "year", "number", "language", "statement", "cancelled", "status"]
            writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            yield buffer.getvalue()
            for row in rows:
                buffer.seek(0)
                buffer.truncate(0)
                writer.writerow(row)
                yield buffer.getvalue()

        return StreamingResponse(stream_csv(), media_type="text/csv")

    def stream_json():
        before, after = Envelope(data=[]).model_dump_json().split("[]", 1)
        yield before + "["
        for position, row in enumerate(rows):
            yield ("," if position else "") + json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        yield "]" + after

    return StreamingResponse(stream_json(), media_type="application/json")
