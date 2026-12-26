"""Catalogue endpoints: years, exams, booklets, areas, disciplines, topics, skills."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.api.v1.deps import (
    CountedRoute,
    PageParams,
    answer_access,
    not_found,
    paginate,
    pagination_params,
)
from app.database.session import get_db
from app.models.entities import (
    Area,
    Competency,
    Discipline,
    Exam,
    ExamBooklet,
    Question,
    Skill,
    Topic,
)
from app.schemas.v1 import (
    AreaOut,
    BookletOut,
    DisciplineOut,
    Envelope,
    ExamOut,
    QuestionPublic,
    QuestionWithAnswer,
    SkillOut,
    TopicOut,
    YearOut,
)
from app.services.questions import (
    QuestionFilters,
    questions_page,
    serialize_questions,
)

router = APIRouter(tags=["catalog"], route_class=CountedRoute)


def _questions_for(db: Session, filters: QuestionFilters, page_params: PageParams, include_answer: bool):
    questions, total = questions_page(db, filters, offset=page_params.offset, limit=page_params.limit)
    data = serialize_questions(db, questions, include_answer=include_answer, filters=filters)
    return paginate(data, page_params, total)


@router.get("/years", response_model=Envelope[list[YearOut]])
def list_years(db: Session = Depends(get_db)):
    rows = db.execute(
        select(
            Question.year,
            func.count(Question.id),
            func.sum(case((Question.status == "published", 1), else_=0)),
        )
        .group_by(Question.year)
        .order_by(Question.year.desc())
    ).all()
    exams_by_year = dict(db.execute(select(Exam.year, func.count(Exam.id)).group_by(Exam.year)).all())
    return Envelope(
        data=[
            YearOut(
                year=int(year),
                questions=int(total),
                published=int(published or 0),
                exams=int(exams_by_year.get(year, 0)),
            )
            for year, total, published in rows
        ]
    )


@router.get("/exams", response_model=Envelope[list[ExamOut]])
def list_exams(
    year: int | None = Query(None, ge=1998, le=2100),
    page_params: PageParams = Depends(pagination_params),
    db: Session = Depends(get_db),
):
    stmt = select(Exam)
    if year:
        stmt = stmt.where(Exam.year == year)
    total = int(
        db.scalar(select(func.count(Exam.id)).where(Exam.year == year) if year else select(func.count(Exam.id))) or 0
    )
    exams = db.scalars(
        stmt.order_by(Exam.year.desc(), Exam.application).offset(page_params.offset).limit(page_params.limit)
    ).all()
    return paginate([ExamOut.model_validate(e) for e in exams], page_params, total)


@router.get("/exams/{exam_id}", response_model=Envelope[ExamOut])
def get_exam(exam_id: str, db: Session = Depends(get_db)):
    exam = db.get(Exam, exam_id)
    if exam is None:
        raise not_found("exam", exam_id)
    return Envelope(data=ExamOut.model_validate(exam))


@router.get("/exams/{exam_id}/booklets", response_model=Envelope[list[BookletOut]])
def exam_booklets(exam_id: str, db: Session = Depends(get_db)):
    exam = db.get(Exam, exam_id)
    if exam is None:
        raise not_found("exam", exam_id)
    booklets = db.scalars(
        select(ExamBooklet)
        .where(ExamBooklet.exam_id == exam_id)
        .order_by(ExamBooklet.day, ExamBooklet.booklet_number, ExamBooklet.stable_key)
    ).all()
    return Envelope(data=[BookletOut.model_validate(b) for b in booklets])


@router.get("/exams/{exam_id}/questions", response_model=Envelope[list[QuestionPublic | QuestionWithAnswer]])
def exam_questions(
    exam_id: str,
    page_params: PageParams = Depends(pagination_params),
    include_answer: bool = Depends(answer_access),
    db: Session = Depends(get_db),
):
    if db.get(Exam, exam_id) is None:
        raise not_found("exam", exam_id)
    return _questions_for(db, QuestionFilters(exam_id=exam_id), page_params, include_answer)


@router.get("/areas", response_model=Envelope[list[AreaOut]])
def list_areas(db: Session = Depends(get_db)):
    areas = db.scalars(select(Area).order_by(Area.name, Area.slug)).all()
    return Envelope(data=[AreaOut.model_validate(a) for a in areas])


@router.get("/areas/{slug}", response_model=Envelope[AreaOut])
def get_area(slug: str, db: Session = Depends(get_db)):
    area = db.scalar(select(Area).where(Area.slug == slug))
    if area is None:
        raise not_found("area", slug)
    return Envelope(data=AreaOut.model_validate(area))


@router.get("/areas/{slug}/questions", response_model=Envelope[list[QuestionPublic | QuestionWithAnswer]])
def area_questions(
    slug: str,
    page_params: PageParams = Depends(pagination_params),
    include_answer: bool = Depends(answer_access),
    db: Session = Depends(get_db),
):
    if db.scalar(select(Area).where(Area.slug == slug)) is None:
        raise not_found("area", slug)
    return _questions_for(db, QuestionFilters(area=slug), page_params, include_answer)


@router.get("/disciplines", response_model=Envelope[list[DisciplineOut]])
def list_disciplines(area: str | None = Query(None), db: Session = Depends(get_db)):
    stmt = select(Discipline).order_by(Discipline.name, Discipline.slug)
    if area:
        stmt = stmt.where(Discipline.area_id.in_(select(Area.id).where(Area.slug == area)))
    return Envelope(data=[DisciplineOut.model_validate(d) for d in db.scalars(stmt).all()])


@router.get("/disciplines/{slug}", response_model=Envelope[DisciplineOut])
def get_discipline(slug: str, db: Session = Depends(get_db)):
    discipline = db.scalar(select(Discipline).where(Discipline.slug == slug))
    if discipline is None:
        raise not_found("discipline", slug)
    return Envelope(data=DisciplineOut.model_validate(discipline))


@router.get("/disciplines/{slug}/topics", response_model=Envelope[list[TopicOut]])
def discipline_topics(slug: str, db: Session = Depends(get_db)):
    discipline = db.scalar(select(Discipline).where(Discipline.slug == slug))
    if discipline is None:
        raise not_found("discipline", slug)
    topics = db.scalars(
        select(Topic).where(Topic.discipline_id == discipline.id).order_by(Topic.depth, Topic.name, Topic.id)
    ).all()
    return Envelope(data=[TopicOut.model_validate(t) for t in topics])


@router.get("/disciplines/{slug}/questions", response_model=Envelope[list[QuestionPublic | QuestionWithAnswer]])
def discipline_questions(
    slug: str,
    page_params: PageParams = Depends(pagination_params),
    include_answer: bool = Depends(answer_access),
    db: Session = Depends(get_db),
):
    if db.scalar(select(Discipline).where(Discipline.slug == slug)) is None:
        raise not_found("discipline", slug)
    return _questions_for(db, QuestionFilters(discipline=slug), page_params, include_answer)


@router.get("/topics", response_model=Envelope[list[TopicOut]])
def list_topics(
    discipline: str | None = Query(None),
    parent: str | None = Query(None),
    db: Session = Depends(get_db),
):
    stmt = select(Topic).order_by(Topic.depth, Topic.name, Topic.id)
    if discipline:
        stmt = stmt.where(Topic.discipline_id.in_(select(Discipline.id).where(Discipline.slug == discipline)))
    if parent:
        stmt = stmt.where(Topic.parent_id == parent)
    return Envelope(data=[TopicOut.model_validate(t) for t in db.scalars(stmt).all()])


@router.get("/topics/{slug}/questions", response_model=Envelope[list[QuestionPublic | QuestionWithAnswer]])
def topic_questions(
    slug: str,
    page_params: PageParams = Depends(pagination_params),
    include_answer: bool = Depends(answer_access),
    db: Session = Depends(get_db),
):
    if db.scalar(select(Topic).where(Topic.slug == slug)) is None:
        raise not_found("topic", slug)
    return _questions_for(db, QuestionFilters(topic=slug), page_params, include_answer)


@router.get("/skills", response_model=Envelope[list[SkillOut]])
def list_skills(area: str | None = Query(None), db: Session = Depends(get_db)):
    stmt = select(Skill, Competency).outerjoin(Competency, Competency.id == Skill.competency_id)
    if area:
        stmt = stmt.where(Skill.area_id.in_(select(Area.id).where(Area.slug == area)))
    rows = db.execute(stmt.order_by(Competency.code, Skill.code, Skill.id)).all()
    return Envelope(
        data=[
            SkillOut(
                id=skill.id,
                code=skill.code,
                description=skill.description,
                area_id=skill.area_id,
                competency_id=skill.competency_id,
                competency_code=competency.code if competency else None,
            )
            for skill, competency in rows
        ]
    )


@router.get("/skills/{code}", response_model=Envelope[SkillOut])
def get_skill(code: str, db: Session = Depends(get_db)):
    row = db.execute(
        select(Skill, Competency).outerjoin(Competency, Competency.id == Skill.competency_id).where(Skill.code == code)
    ).first()
    if row is None:
        raise not_found("skill", code)
    skill, competency = row
    return Envelope(
        data=SkillOut(
            id=skill.id,
            code=skill.code,
            description=skill.description,
            area_id=skill.area_id,
            competency_id=skill.competency_id,
            competency_code=competency.code if competency else None,
        )
    )


@router.get("/booklets/{stable_key}/questions", response_model=Envelope[list[QuestionPublic | QuestionWithAnswer]])
def booklet_questions(
    stable_key: str,
    page_params: PageParams = Depends(pagination_params),
    include_answer: bool = Depends(answer_access),
    db: Session = Depends(get_db),
):
    if db.scalar(select(ExamBooklet).where(ExamBooklet.stable_key == stable_key)) is None:
        raise not_found("booklet", stable_key)
    return _questions_for(db, QuestionFilters(booklet=stable_key), page_params, include_answer)
