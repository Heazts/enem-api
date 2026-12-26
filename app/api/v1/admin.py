"""Admin-only question review and report moderation endpoints."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.api.v1.deps import (
    ApiError,
    CountedRoute,
    PageParams,
    not_found,
    paginate,
    pagination_params,
    require_admin,
)
from app.database.session import get_db
from app.models.entities import (
    AnswerKey,
    ApiKey,
    Area,
    AuditLog,
    Question,
    QuestionAlternative,
    QuestionReport,
    QuestionVersion,
    SourceDocument,
)
from app.schemas.v1 import (
    Envelope,
    QuestionReportAdminOut,
    QuestionReportResolutionRequest,
    QuestionReviewDecisionOut,
    QuestionReviewDecisionRequest,
    ReviewQuestionOut,
)
from app.services.questions import current_id, load_full, serialize_questions
from importer.text_quality import is_undecodable
from importer.validators.question_validator import FIRST_YEAR_WITH_AREAS

router = APIRouter(prefix="/admin", tags=["admin"], route_class=CountedRoute)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _verified_documents(session: Session, document_ids: set[str | None]) -> dict[str, SourceDocument]:
    """The official documents with a usable hash among the given ids."""
    documents = session.scalars(
        select(SourceDocument).options(selectinload(SourceDocument.source)).where(SourceDocument.id.in_(document_ids))
    )
    return {
        document.id: document
        for document in documents
        if document.source is not None and document.source.is_official and SHA256_RE.fullmatch(document.sha256 or "")
    }


def _verified_document(session: Session, document_id: str | None) -> SourceDocument | None:
    return _verified_documents(session, {document_id}).get(document_id)


def _flags_by_question(session: Session, questions: Sequence[Question]) -> dict[str, list[str]]:
    """What keeps each question from being published, loaded once for all of them."""
    question_ids = [question.id for question in questions]
    alternatives: dict[str, list[QuestionAlternative]] = defaultdict(list)
    for item in session.scalars(select(QuestionAlternative).where(QuestionAlternative.question_id.in_(question_ids))):
        alternatives[item.question_id].append(item)
    answers = {
        (answer.question_id, answer.language): answer
        for answer in session.scalars(
            select(AnswerKey).where(
                AnswerKey.question_id.in_(question_ids),
                AnswerKey.is_official.is_(True),
                AnswerKey.letter.is_not(None),
            )
        )
    }
    documents = _verified_documents(
        session,
        {answer.source_document_id for answer in answers.values()}
        | {occurrence.source_document_id for question in questions for occurrence in question.occurrences},
    )
    return {
        question.id: _flags_of(
            question, alternatives[question.id], answers.get((question.id, question.language)), documents
        )
        for question in questions
    }


def _flags_of(
    question: Question,
    alternatives: list[QuestionAlternative],
    answer: AnswerKey | None,
    documents: dict[str, SourceDocument],
) -> list[str]:
    flags: list[str] = []
    statement = question.statement_plain_text or ""
    if len(statement.strip()) < 20:
        flags.append("statement_missing_or_short")
    if is_undecodable(statement):
        flags.append("statement_undecodable")
    # Editions before 2009 were not organised into areas; there the gap is the fact.
    if question.area_id is None and question.year >= FIRST_YEAR_WITH_AREAS:
        flags.append("area_missing")

    letters = {item.letter for item in alternatives}
    if len(alternatives) != 5 or letters != set("ABCDE"):
        flags.append("alternatives_incomplete")
    if any(not (item.text_plain or "").strip() and item.asset_id is None for item in alternatives):
        flags.append("alternative_content_missing")
    if any(is_undecodable(item.text_plain) for item in alternatives):
        flags.append("alternative_undecodable")

    if answer is None:
        flags.append("official_answer_missing")
    elif answer.letter not in letters:
        flags.append("answer_not_in_alternatives")
    elif answer.source_document_id not in documents:
        flags.append("answer_source_unverified")

    # Each booklet's key is a statement of its own about the question.
    official_letters = {occurrence.official_letter for occurrence in question.occurrences}
    official_letters.add(answer.letter if answer else None)
    if len(official_letters - {None}) > 1 or "ANSWER_CONFLICT" in (question.review_reasons or []):
        flags.append("answer_conflict")

    if not any(
        occurrence.page is not None
        and occurrence.source_document_id in documents
        and documents[occurrence.source_document_id].kind == "prova"
        for occurrence in question.occurrences
    ):
        flags.append("question_source_unverified")
    if question.cancelled:
        flags.append("question_cancelled")
    return flags


def _question_flags(session: Session, question: Question) -> list[str]:
    return _flags_by_question(session, [question])[question.id]


def _snapshot(session: Session, question: Question) -> dict:
    alternatives = session.scalars(
        select(QuestionAlternative)
        .where(QuestionAlternative.question_id == question.id)
        .order_by(QuestionAlternative.letter)
    ).all()
    answer_keys = session.scalars(
        select(AnswerKey).where(AnswerKey.question_id == question.id).order_by(AnswerKey.language)
    ).all()
    return {
        "status": question.status,
        "review_status": question.review_status,
        "review_reasons": question.review_reasons,
        "area_id": question.area_id,
        "statement_plain_text": question.statement_plain_text,
        "alternatives": [
            {
                "letter": item.letter,
                "text_plain": item.text_plain,
                "asset_id": item.asset_id,
            }
            for item in alternatives
        ],
        "answer_keys": [
            {
                "language": item.language,
                "letter": item.letter,
                "is_official": item.is_official,
                "source_document_id": item.source_document_id,
                "source_page": item.source_page,
            }
            for item in answer_keys
        ],
    }


@router.get("/reviews", response_model=Envelope[list[ReviewQuestionOut]])
def review_queue(
    status: str = Query(
        "needs_review",
        pattern="^(all|pending|processing|needs_review|validated|published|rejected)$",
    ),
    year: int | None = Query(None, ge=1998, le=2100),
    page_params: PageParams = Depends(pagination_params),
    _: ApiKey = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Return a paginated, source-backed review queue; never expose it publicly."""
    statement = select(Question)
    count_statement = select(func.count(Question.id))
    if status != "all":
        statement = statement.where(Question.status == status)
        count_statement = count_statement.where(Question.status == status)
    if year is not None:
        statement = statement.where(Question.year == year)
        count_statement = count_statement.where(Question.year == year)

    total = int(db.scalar(count_statement) or 0)
    questions = load_full(
        db,
        statement.order_by(Question.data_quality_score.asc().nulls_first(), Question.year.desc(), Question.id)
        .offset(page_params.offset)
        .limit(page_params.limit),
    )
    serialized = serialize_questions(db, questions, include_answer=True)
    flags = _flags_by_question(db, questions)
    report_counts = (
        dict(
            db.execute(
                select(QuestionReport.question_id, func.count(QuestionReport.id))
                .where(QuestionReport.question_id.in_([question.id for question in questions]))
                .group_by(QuestionReport.question_id)
            ).all()
        )
        if questions
        else {}
    )

    data = [
        ReviewQuestionOut(
            id=question.id,
            year=question.year,
            application=question.application,
            language=question.language,
            status=question.status,
            review_status=question.review_status,
            area_slug=item.area.slug if item.area else None,
            statement=item.statement,
            alternatives=item.alternatives,
            official_answer=item.correct_answer,
            source_url=item.source.url if item.source else None,
            source_sha256=item.source.document_sha256 if item.source else None,
            source_page=item.source.page if item.source else None,
            flags=flags[question.id],
            review_reasons=list(question.review_reasons or []),
            report_count=int(report_counts.get(question.id, 0)),
        )
        for question, item in zip(questions, serialized, strict=True)
    ]
    return paginate(data, page_params, total)


@router.post(
    "/reviews/{question_id}",
    response_model=Envelope[QuestionReviewDecisionOut],
)
def decide_question_review(
    question_id: str,
    payload: QuestionReviewDecisionRequest,
    api_key: ApiKey = Depends(require_admin),
    db: Session = Depends(get_db),
):
    question = db.scalar(
        select(Question)
        .options(
            selectinload(Question.alternatives),
            selectinload(Question.occurrences),
        )
        .where(Question.id == current_id(db, question_id))
        .with_for_update()
    )
    if question is None:
        raise not_found("question", question_id)

    before = _snapshot(db, question)

    if payload.area_slug is not None:
        area = db.scalar(select(Area).where(Area.slug == payload.area_slug))
        if area is None:
            raise ApiError(422, "UNKNOWN_AREA", "Area slug does not exist", {"slug": payload.area_slug})
        question.area_id = area.id

    if payload.statement is not None:
        question.statement_plain_text = payload.statement.strip()
        question.statement_html = None
        question.statement_markdown = None
        question.statement_latex = None

    if payload.alternatives is not None:
        letters = [item.letter for item in payload.alternatives]
        if set(letters) != set("ABCDE") or len(set(letters)) != 5:
            raise ApiError(
                422,
                "INVALID_ALTERNATIVES",
                "A complete correction must include each alternative A-E exactly once",
            )
        existing = {
            item.letter: item
            for item in db.scalars(select(QuestionAlternative).where(QuestionAlternative.question_id == question.id))
        }
        for position, correction in enumerate(sorted(payload.alternatives, key=lambda item: item.letter)):
            alternative = existing.get(correction.letter)
            if alternative is None:
                alternative = QuestionAlternative(
                    question_id=question.id,
                    letter=correction.letter,
                    position=position,
                )
                db.add(alternative)
            alternative.text_plain = correction.text.strip() or None
            alternative.text_html = None
            alternative.position = position

    if payload.answer_letter is not None:
        if (payload.answer_source_document_id is None) != (payload.answer_source_page is None):
            raise ApiError(
                422,
                "INCOMPLETE_ANSWER_PROVENANCE",
                "An answer source document and page must be supplied together",
            )
        answer = db.scalar(
            select(AnswerKey).where(
                AnswerKey.question_id == question.id,
                AnswerKey.language == question.language,
            )
        )
        if answer is None:
            if payload.answer_source_document_id is None:
                raise ApiError(
                    422,
                    "ANSWER_SOURCE_REQUIRED",
                    "A new official answer requires a verified source document and page",
                )
            answer_document = _verified_document(db, payload.answer_source_document_id)
            if answer_document is None:
                raise ApiError(
                    422,
                    "UNVERIFIED_ANSWER_SOURCE",
                    "Answer source must be an official document with a SHA-256 hash",
                )
            answer = AnswerKey(
                question_id=question.id,
                language=question.language,
                is_official=True,
                source_document_id=answer_document.id,
                source_page=payload.answer_source_page,
            )
            db.add(answer)
        elif not answer.is_official:
            raise ApiError(
                409,
                "NON_OFFICIAL_ANSWER",
                "A suggested answer cannot be changed through the official review workflow",
            )
        elif payload.answer_source_document_id is not None:
            answer_document = _verified_document(db, payload.answer_source_document_id)
            if answer_document is None:
                raise ApiError(
                    422,
                    "UNVERIFIED_ANSWER_SOURCE",
                    "Answer source must be an official document with a SHA-256 hash",
                )
            answer.source_document_id = answer_document.id
            answer.source_page = payload.answer_source_page
        elif answer.letter != payload.answer_letter:
            raise ApiError(
                422,
                "ANSWER_SOURCE_REQUIRED",
                "A changed official answer requires a verified source document and page",
            )
        answer.letter = payload.answer_letter

    if payload.decision == "publish":
        db.flush()
        if question.cancelled:
            raise ApiError(409, "QUESTION_CANCELLED", "A cancelled question cannot be published")
        flags = _question_flags(db, question)
        if payload.answer_source_document_id is not None:
            # The reviewer states which letter is right and the document that says so.
            flags = [flag for flag in flags if flag != "answer_conflict"]
        if flags:
            raise ApiError(
                409,
                "QUESTION_REVIEW_BLOCKED",
                "Correct all blocking data and provenance issues before publishing",
                {"flags": flags},
            )
        question.status = "published"
        question.review_status = "approved"
        question.review_reasons = None
        question.reviewed_by = api_key.name
        question.reviewed_at = datetime.now(timezone.utc)
    elif payload.decision == "reject":
        question.status = "rejected"
        question.review_status = "rejected"
    else:
        question.status = "needs_review"
        question.review_status = "needs_review"

    db.flush()
    after = _snapshot(db, question)
    current_version = int(
        db.scalar(select(func.max(QuestionVersion.version)).where(QuestionVersion.question_id == question.id)) or 0
    )
    version = current_version + 1
    db.add(
        QuestionVersion(
            question_id=question.id,
            version=version,
            snapshot=before,
            change_reason=payload.note.strip(),
            changed_by=api_key.name,
        )
    )
    db.add(
        AuditLog(
            actor=api_key.name,
            action=f"question.review.{payload.decision}",
            entity_type="question",
            entity_id=question.id,
            old_value=before,
            new_value=after,
        )
    )
    db.commit()
    db.refresh(question)
    if payload.decision != "publish":
        flags = _question_flags(db, question)

    return Envelope(
        data=QuestionReviewDecisionOut(
            id=question.id,
            status=question.status,
            review_status=question.review_status,
            version=version,
            flags=flags,
        )
    )


@router.get("/reports", response_model=Envelope[list[QuestionReportAdminOut]])
def list_question_reports(
    status: str = Query("open", pattern="^(all|open|investigating|resolved|dismissed)$"),
    page_params: PageParams = Depends(pagination_params),
    _: ApiKey = Depends(require_admin),
    db: Session = Depends(get_db),
):
    statement = select(QuestionReport)
    count_statement = select(func.count(QuestionReport.id))
    if status != "all":
        statement = statement.where(QuestionReport.status == status)
        count_statement = count_statement.where(QuestionReport.status == status)
    total = int(db.scalar(count_statement) or 0)
    reports = db.scalars(
        statement.order_by(QuestionReport.created_at.asc(), QuestionReport.id)
        .offset(page_params.offset)
        .limit(page_params.limit)
    ).all()
    return paginate(
        [QuestionReportAdminOut.model_validate(report, from_attributes=True) for report in reports],
        page_params,
        total,
    )


@router.patch("/reports/{report_id}", response_model=Envelope[QuestionReportAdminOut])
def resolve_question_report(
    report_id: str,
    payload: QuestionReportResolutionRequest,
    api_key: ApiKey = Depends(require_admin),
    db: Session = Depends(get_db),
):
    report = db.scalar(select(QuestionReport).where(QuestionReport.id == report_id).with_for_update())
    if report is None:
        raise not_found("question_report", report_id)
    if payload.status in {"resolved", "dismissed"} and not payload.resolution_note:
        raise ApiError(
            422,
            "RESOLUTION_NOTE_REQUIRED",
            "Resolved or dismissed reports require a resolution note",
        )

    old_value = {"status": report.status, "resolution_note": report.resolution_note}
    report.status = payload.status
    report.resolution_note = payload.resolution_note.strip() if payload.resolution_note else None
    new_value = {"status": report.status, "resolution_note": report.resolution_note}
    db.add(
        AuditLog(
            actor=api_key.name,
            action="question_report.moderate",
            entity_type="question_report",
            entity_id=report.id,
            old_value=old_value,
            new_value=new_value,
        )
    )
    db.commit()
    db.refresh(report)
    return Envelope(data=QuestionReportAdminOut.model_validate(report, from_attributes=True))
