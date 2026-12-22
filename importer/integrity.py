"""Dataset integrity checks, statistics and the post-import audit report.

Every number returned here is computed from the database. Nothing is
hard-coded, estimated or padded.
"""

from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.entities import (
    AnswerKey,
    Area,
    Exam,
    ExamBooklet,
    ImportIssue,
    ImportJob,
    Question,
    QuestionAlias,
    QuestionAlternative,
    QuestionAsset,
    QuestionOccurrence,
    SourceDocument,
)
from importer.validators.question_validator import FIRST_YEAR_WITH_AREAS

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _count(session: Session, stmt) -> int:
    return int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)


def run_integrity_checks(session: Session) -> dict:
    """Detects the failure modes listed in specification section 64."""
    checks: dict[str, list] = {}

    alt_counts = (
        select(QuestionAlternative.question_id, func.count().label("n"))
        .group_by(QuestionAlternative.question_id)
        .subquery()
    )

    questions_without_alternatives = session.scalars(
        select(Question.id).where(~Question.id.in_(select(QuestionAlternative.question_id).distinct()))
    ).all()
    checks["questions_without_alternatives"] = list(questions_without_alternatives)

    wrong_alternative_count = session.execute(
        select(alt_counts.c.question_id, alt_counts.c.n).where(alt_counts.c.n != 5)
    ).all()
    checks["questions_with_wrong_alternative_count"] = [
        {"question_id": qid, "alternatives": n} for qid, n in wrong_alternative_count
    ]

    questions_without_occurrence = session.scalars(
        select(Question.id).where(~Question.id.in_(select(QuestionOccurrence.question_id).distinct()))
    ).all()
    checks["questions_without_occurrence"] = list(questions_without_occurrence)

    # Editions before 2009 were not organised into the four knowledge areas, so
    # a missing area there is the truth rather than a parsing failure.
    questions_without_area = session.scalars(
        select(Question.id).where(Question.area_id.is_(None), Question.year >= FIRST_YEAR_WITH_AREAS)
    ).all()
    checks["questions_without_area"] = list(questions_without_area)
    published_without_area = session.scalars(
        select(Question.id).where(
            Question.status == "published",
            Question.area_id.is_(None),
            Question.year >= FIRST_YEAR_WITH_AREAS,
        )
    ).all()
    checks["published_without_area"] = list(published_without_area)

    # An answer letter that does not exist among the question's alternatives.
    invalid_answers = session.execute(
        select(AnswerKey.question_id, AnswerKey.letter)
        .where(AnswerKey.is_official.is_(True), AnswerKey.letter.is_not(None))
        .where(
            ~select(QuestionAlternative.id)
            .where(
                QuestionAlternative.question_id == AnswerKey.question_id,
                QuestionAlternative.letter == AnswerKey.letter,
            )
            .exists()
        )
    ).all()
    checks["invalid_answer_keys"] = [{"question_id": qid, "letter": letter} for qid, letter in invalid_answers]

    published_without_answer = session.scalars(
        select(Question.id)
        .where(Question.status == "published", Question.cancelled.is_(False))
        .where(
            ~select(AnswerKey.id)
            .where(
                AnswerKey.question_id == Question.id,
                AnswerKey.is_official.is_(True),
                AnswerKey.letter.is_not(None),
            )
            .exists()
        )
    ).all()
    checks["published_without_answer"] = list(published_without_answer)

    published_cancelled = session.scalars(
        select(Question.id).where(
            Question.cancelled.is_(True),
            Question.status == "published",
        )
    ).all()
    checks["published_cancelled_questions"] = list(published_cancelled)

    occurrences_without_document = session.scalars(
        select(QuestionOccurrence.id).where(QuestionOccurrence.source_document_id.is_(None))
    ).all()
    checks["occurrences_without_source_document"] = list(occurrences_without_document)

    occurrences_without_page = session.scalars(
        select(QuestionOccurrence.id).where(QuestionOccurrence.page.is_(None))
    ).all()
    checks["occurrences_without_page"] = list(occurrences_without_page)

    impossible_numbers = session.scalars(
        select(QuestionOccurrence.id).where((QuestionOccurrence.number < 1) | (QuestionOccurrence.number > 250))
    ).all()
    checks["impossible_question_numbers"] = list(impossible_numbers)

    assets_without_document = session.scalars(
        select(QuestionAsset.id).where(QuestionAsset.source_document_id.is_(None))
    ).all()
    checks["assets_without_source_document"] = list(assets_without_document)

    documents_without_hash = session.scalars(select(SourceDocument.id).where(SourceDocument.sha256.is_(None))).all()
    checks["source_documents_without_hash"] = list(documents_without_hash)
    documents_with_invalid_hash = [
        document_id
        for document_id, digest in session.execute(
            select(SourceDocument.id, SourceDocument.sha256).where(SourceDocument.sha256.is_not(None))
        )
        if not SHA256_RE.fullmatch(digest or "")
    ]
    checks["source_documents_with_invalid_hash"] = documents_with_invalid_hash

    duplicates_pending = session.scalars(select(Question.id).where(Question.duplicate_of_id.is_not(None))).all()
    checks["questions_marked_duplicate"] = list(duplicates_pending)

    identical = session.execute(
        select(Question.year, Question.application, func.count())
        .group_by(Question.year, Question.application, Question.content_hash)
        .having(func.count() > 1)
    ).all()
    checks["identical_questions"] = [
        {"year": year, "application": application, "copies": copies} for year, application, copies in identical
    ]

    # An old id must lead to one question, and not hide another one.
    aliases_without_question = session.scalars(
        select(QuestionAlias.old_id).where(QuestionAlias.question_id.not_in(select(Question.id)))
    ).all()
    checks["aliases_without_question"] = list(aliases_without_question)
    aliases_of_live_questions = session.scalars(
        select(QuestionAlias.old_id).join(Question, Question.id == QuestionAlias.old_id)
    ).all()
    checks["aliases_of_live_questions"] = list(aliases_of_live_questions)

    failures = {name: found for name, found in checks.items() if found}
    return {
        "ok": not failures,
        "checked": sorted(checks),
        "failures": {name: len(found) for name, found in failures.items()},
        "details": {name: found[:25] for name, found in failures.items()},
    }


def dataset_stats(session: Session) -> dict:
    total_questions = int(session.scalar(select(func.count(Question.id))) or 0)
    published = int(session.scalar(select(func.count(Question.id)).where(Question.status == "published")) or 0)

    by_year = session.execute(
        select(Question.year, func.count(Question.id)).group_by(Question.year).order_by(Question.year)
    ).all()
    by_area = session.execute(
        select(Area.slug, func.count(Question.id)).join(Question, Question.area_id == Area.id).group_by(Area.slug)
    ).all()
    by_language = session.execute(select(Question.language, func.count(Question.id)).group_by(Question.language)).all()
    by_status = session.execute(select(Question.status, func.count(Question.id)).group_by(Question.status)).all()

    return {
        "total_questions": total_questions,
        "published_questions": published,
        "total_exams": int(session.scalar(select(func.count(Exam.id))) or 0),
        "total_booklets": int(session.scalar(select(func.count(ExamBooklet.id))) or 0),
        "total_occurrences": int(session.scalar(select(func.count(QuestionOccurrence.id))) or 0),
        "total_alternatives": int(session.scalar(select(func.count(QuestionAlternative.id))) or 0),
        "total_answer_keys": int(session.scalar(select(func.count(AnswerKey.id))) or 0),
        "total_assets": int(session.scalar(select(func.count(QuestionAsset.id))) or 0),
        "source_documents": int(session.scalar(select(func.count(SourceDocument.id))) or 0),
        "years_available": [int(y) for y, _ in by_year],
        "questions_by_year": {int(y): int(c) for y, c in by_year},
        "questions_by_area": {slug: int(c) for slug, c in by_area},
        "questions_by_language": {lang: int(c) for lang, c in by_language},
        "questions_by_status": {status: int(c) for status, c in by_status},
    }


def audit_report(session: Session) -> dict:
    """Post-import audit (specification section 96)."""
    stats = dataset_stats(session)

    jobs = session.execute(select(ImportJob.status, func.count(ImportJob.id)).group_by(ImportJob.status)).all()
    issues = session.execute(select(ImportIssue.stage, func.count(ImportIssue.id)).group_by(ImportIssue.stage)).all()

    without_answer = int(
        session.scalar(
            select(func.count(Question.id)).where(
                Question.cancelled.is_(False),
                ~Question.id.in_(
                    select(AnswerKey.question_id).where(
                        AnswerKey.is_official.is_(True),
                        AnswerKey.letter.is_not(None),
                    )
                ),
            )
        )
        or 0
    )
    needs_review = int(session.scalar(select(func.count(Question.id)).where(Question.status == "needs_review")) or 0)
    avg_quality = session.scalar(select(func.avg(Question.data_quality_score)))

    per_year_success = {}
    for year, total in session.execute(select(Question.year, func.count(Question.id)).group_by(Question.year)).all():
        ok = int(
            session.scalar(select(func.count(Question.id)).where(Question.year == year, Question.status == "published"))
            or 0
        )
        per_year_success[int(year)] = {
            "questions": int(total),
            "published": ok,
            "success_rate": round(ok / total, 4) if total else 0.0,
        }

    return {
        "documents_registered": stats["source_documents"],
        "exams": stats["total_exams"],
        "booklets": stats["total_booklets"],
        "questions_detected": stats["total_questions"],
        "questions_published": stats["published_questions"],
        "questions_needing_review": needs_review,
        "questions_without_answer_key": without_answer,
        "questions_marked_duplicate": int(
            session.scalar(select(func.count(Question.id)).where(Question.duplicate_of_id.is_not(None))) or 0
        ),
        "assets_extracted": stats["total_assets"],
        "average_data_quality_score": round(float(avg_quality), 4) if avg_quality else None,
        "import_jobs_by_status": {status: int(c) for status, c in jobs},
        "import_issues_by_stage": {stage: int(c) for stage, c in issues},
        "success_rate_by_year": per_year_success,
    }
