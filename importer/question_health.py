"""Read-only, exhaustive check of questions served by the API."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models.entities import AuditLog, Question, QuestionAlternative, QuestionVersion
from app.services.questions import SerializationContext, load_full, serialize_question
from importer.integrity import SHA256_RE
from importer.text_quality import is_undecodable
from importer.validators.question_validator import FIRST_YEAR_WITH_AREAS

VISUAL_REFERENCE_RE = re.compile(
    r"\b(?:a figura|na figura|o gr[aá]fico|no gr[aá]fico|a tabela|na tabela|o mapa|no mapa|diagrama)\b",
    re.IGNORECASE,
)


def verify_published_questions(
    session: Session,
    *,
    assets_dir: Path,
    assets_base_url: str = "/assets",
    local_assets: bool = True,
    batch_size: int = 100,
) -> dict:
    """Exercise both API serializers and check every published record and local asset.

    This does not compare transcribed text with the original PDF. That needs
    human review or a separate source-level verification step.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be positive")

    status_counts = {
        status: int(count)
        for status, count in session.execute(select(Question.status, func.count(Question.id)).group_by(Question.status))
    }
    ids = list(session.scalars(select(Question.id).where(Question.status == "published").order_by(Question.id)))
    root = assets_dir.resolve()
    prefix = assets_base_url.rstrip("/") + "/"
    issues: Counter[str] = Counter()
    examples: dict[str, list[str]] = defaultdict(list)
    failed_ids: set[str] = set()
    failed_by_year: Counter[int] = Counter()
    visual_review_ids: list[str] = []

    def flag(code: str, question: Question) -> None:
        issues[code] += 1
        if len(examples[code]) < 10:
            examples[code].append(question.id)
        if question.id not in failed_ids:
            failed_ids.add(question.id)
            failed_by_year[question.year] += 1

    for start in range(0, len(ids), batch_size):
        batch = load_full(session, select(Question).where(Question.id.in_(ids[start : start + batch_size])))
        context = SerializationContext.build(session, batch)
        for question in batch:
            if question.cancelled:
                flag("published_cancelled", question)
            if question.area_id is None and question.year >= FIRST_YEAR_WITH_AREAS:
                flag("published_without_area", question)
            if not question.statement_plain_text or len(question.statement_plain_text.strip()) < 20:
                flag("missing_statement", question)

            letters = {alt.letter for alt in question.alternatives}
            if len(question.alternatives) != 5 or letters != set("ABCDE"):
                flag("invalid_alternatives", question)
            if any(
                is_undecodable(t)
                for t in (question.statement_plain_text, *(a.text_plain for a in question.alternatives))
            ):
                flag("undecodable_text", question)
            if any(not (alt.text_plain or "").strip() and not alt.asset_id for alt in question.alternatives):
                flag("empty_alternative", question)

            official_answers = [
                key
                for key in question.answer_keys
                if key.is_official and key.language == question.language and key.letter is not None
            ]
            if not question.cancelled and not official_answers:
                flag("missing_official_answer_for_language", question)
            if any(key.letter not in letters for key in official_answers):
                flag("answer_not_in_alternatives", question)
            if len({key.letter for key in official_answers}) > 1:
                flag("conflicting_official_answers", question)

            if not question.occurrences:
                flag("missing_occurrence", question)
            if question.has_image and not question.assets:
                flag("image_flag_without_asset", question)
            if not question.assets and VISUAL_REFERENCE_RE.search(
                " ".join((question.statement_plain_text or "", question.support_text or ""))
            ):
                visual_review_ids.append(question.id)
            for asset in question.assets:
                if local_assets:
                    if not asset.file_url or not asset.file_url.startswith(prefix):
                        flag("invalid_local_asset_url", question)
                        continue
                    path = (root / asset.file_url[len(prefix) :]).resolve()
                    if not path.is_relative_to(root) or not path.is_file():
                        flag("missing_local_asset", question)

            try:
                public = serialize_question(session, question, context=context)
                answered = serialize_question(session, question, context=context, include_answer=True)
                public_data = public.model_dump(mode="json")
                answered_data = answered.model_dump(mode="json")
            except Exception:  # noqa: BLE001 - report each bad record and keep checking
                flag("serialization_error", question)
                continue

            if "correct_answer" in public_data:
                flag("public_answer_leak", question)
            source = answered_data.get("source")
            if (
                not source
                or not source.get("is_official")
                or not SHA256_RE.fullmatch(source.get("document_sha256") or "")
                or not source.get("page")
            ):
                flag("missing_official_provenance", question)
            if question.cancelled:
                if answered_data.get("correct_answer") is not None:
                    flag("cancelled_answer_exposed", question)
            elif official_answers and answered_data.get("correct_answer") not in {
                key.letter for key in official_answers
            }:
                flag("serialized_answer_mismatch", question)

    return {
        "ok": not issues,
        "total_questions": sum(status_counts.values()),
        "questions_by_status": status_counts,
        "published_checked": len(ids),
        "published_passing": len(ids) - len(failed_ids),
        "published_with_issues": len(failed_ids),
        "issue_counts": dict(sorted(issues.items())),
        "examples": dict(sorted(examples.items())),
        "failed_by_year": dict(sorted(failed_by_year.items())),
        "visual_review_candidates": {
            "count": len(visual_review_ids),
            "examples": visual_review_ids[:25],
            "note": (
                "Text mentions a figure, graph, table, map or diagram but no asset is linked; "
                "manual PDF review required"
            ),
        },
        "scope": "API serialization, answer consistency, provenance and local assets; not PDF transcription",
    }


def quarantine_invalid_published(session: Session, *, apply: bool = False) -> dict:
    """Move provably invalid published records to review, preserving history.

    The only automatic reasons are cancellation, an unidentified area (from
    2009 on - earlier editions had no areas) and a text that lost characters. No answer, text or classification
    is invented. The caller owns the transaction.
    """
    from app.api.v1.admin import _snapshot

    published = (
        session.execute(select(Question.id, Question.statement_plain_text).where(Question.status == "published")).all()
        + session.execute(
            select(QuestionAlternative.question_id, QuestionAlternative.text_plain)
            .join(Question, Question.id == QuestionAlternative.question_id)
            .where(Question.status == "published")
        ).all()
    )
    unreadable = {question_id for question_id, text in published if is_undecodable(text)}
    questions = list(
        session.scalars(
            select(Question)
            .where(
                Question.status == "published",
                or_(
                    Question.cancelled.is_(True),
                    and_(Question.area_id.is_(None), Question.year >= FIRST_YEAR_WITH_AREAS),
                    Question.id.in_(unreadable),
                ),
            )
            .order_by(Question.id)
        )
    )
    result = {
        "applied": apply,
        "matched": len(questions),
        "cancelled": sum(bool(q.cancelled) for q in questions),
        "without_area": sum(q.area_id is None and q.year >= FIRST_YEAR_WITH_AREAS for q in questions),
        "unreadable": len(unreadable),
        "question_ids": [q.id for q in questions],
    }
    if not apply:
        return result

    for question in questions:
        before = _snapshot(session, question)
        version = (
            int(
                session.scalar(
                    select(func.max(QuestionVersion.version)).where(QuestionVersion.question_id == question.id)
                )
                or 0
            )
            + 1
        )
        question.status = "needs_review"
        question.review_status = "needs_review"
        if question.id in unreadable:
            question.review_reasons = [*(question.review_reasons or []), "UNDECODABLE_TEXT"]
        after = _snapshot(session, question)
        session.add(
            QuestionVersion(
                question_id=question.id,
                version=version,
                snapshot=before,
                change_reason="Quarantined by verify-questions: cancelled, area missing or text unreadable",
                changed_by="question-audit",
            )
        )
        session.add(
            AuditLog(
                actor="question-audit",
                action="question.review.quarantine",
                entity_type="question",
                entity_id=question.id,
                old_value=before,
                new_value=after,
            )
        )
    session.flush()
    return result
