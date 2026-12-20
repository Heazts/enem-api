"""Keep the database in step with the catalogue.

The catalogue (``data/metadata/<year>.json``) is the list of official booklets
the project imports. When it changes - an older version named the 2016 second
application differently, for example - booklets imported under the old names
stay in the database with their occurrences, so their questions keep being
served with provenance that no longer matches any catalogued document.

Removing them is deliberate and audited: the default run only reports what
would go, ``apply=True`` deletes it and writes one audit entry per booklet.

A question is deleted only when *every* occurrence it has belongs to a stale
booklet; a question also printed in a catalogued booklet merely loses the stale
occurrence. A question that carries history or user data (review versions,
reports, attempts, solutions, statistics or curated classification) is never
deleted automatically: it and its occurrence are kept, together with the
booklet, and listed for a human to decide.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.entities import (
    AuditLog,
    Exam,
    ExamBooklet,
    Question,
    QuestionAttempt,
    QuestionDiscipline,
    QuestionOccurrence,
    QuestionReport,
    QuestionSkill,
    QuestionSolution,
    QuestionStatistic,
    QuestionTopic,
    QuestionVersion,
)
from importer.catalog import DEFAULT_METADATA_DIR, available_years, load_year

ACTOR = "catalog-maintenance"

# Rows that record something about a question beyond what the importer derives
# from the PDF. Deleting the question would orphan or destroy them.
HISTORY_MODELS = (
    QuestionVersion,
    QuestionReport,
    QuestionAttempt,
    QuestionSolution,
    QuestionStatistic,
    QuestionDiscipline,
    QuestionTopic,
    QuestionSkill,
)


def catalogued_booklet_keys(
    metadata_dir: Path = DEFAULT_METADATA_DIR,
) -> tuple[set[str], set[int]]:
    """Stable keys of every catalogued booklet, and the years that could be read.

    A year whose catalogue is missing or unreadable is left out of the second
    set, so nothing from that year is ever treated as stale - an unreadable file
    must not look like an empty catalogue.
    """
    keys: set[str] = set()
    readable: set[int] = set()
    for year in available_years(metadata_dir):
        try:
            targets = load_year(year, metadata_dir=metadata_dir)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        readable.add(year)
        keys.update(target.stable_key for target in targets)
    return keys, readable


def _questions_with_history(session: Session, question_ids: set[str]) -> set[str]:
    found: set[str] = set()
    if not question_ids:
        return found
    for model in HISTORY_MODELS:
        found.update(session.scalars(select(model.question_id).where(model.question_id.in_(question_ids)).distinct()))
    return found


def prune_stale_booklets(
    session: Session,
    *,
    apply: bool = False,
    metadata_dir: Path = DEFAULT_METADATA_DIR,
) -> dict:
    """Report, and with ``apply`` delete, booklets the catalogue no longer lists.

    The caller owns the transaction.
    """
    keys, readable_years = catalogued_booklet_keys(metadata_dir)
    rows = session.execute(
        select(ExamBooklet, Exam.year).join(Exam, Exam.id == ExamBooklet.exam_id).order_by(ExamBooklet.stable_key)
    ).all()
    stale = [(booklet, year) for booklet, year in rows if year in readable_years and booklet.stable_key not in keys]
    stale_ids = {booklet.id for booklet, _ in stale}

    occurrences = (
        session.scalars(select(QuestionOccurrence).where(QuestionOccurrence.booklet_id.in_(stale_ids))).all()
        if stale_ids
        else []
    )
    touched = {occurrence.question_id for occurrence in occurrences}
    shared = (
        set(
            session.scalars(
                select(QuestionOccurrence.question_id)
                .where(
                    QuestionOccurrence.question_id.in_(touched),
                    QuestionOccurrence.booklet_id.not_in(stale_ids),
                )
                .distinct()
            )
        )
        if touched
        else set()
    )
    only_stale = touched - shared
    protected = _questions_with_history(session, only_stale)
    deletable = only_stale - protected
    status_by_id = (
        dict(session.execute(select(Question.id, Question.status).where(Question.id.in_(only_stale))).all())
        if only_stale
        else {}
    )

    booklets_report = []
    for booklet, year in stale:
        own = [o for o in occurrences if o.booklet_id == booklet.id]
        own_questions = {o.question_id for o in own}
        booklets_report.append(
            {
                "stable_key": booklet.stable_key,
                "year": year,
                "occurrences": len(own),
                "questions_only_here": len(own_questions & only_stale),
                "published_only_here": sum(
                    1 for qid in own_questions & only_stale if status_by_id.get(qid) == "published"
                ),
                "kept_because_of_history": sorted(own_questions & protected),
            }
        )

    result = {
        "applied": apply,
        "catalogued_booklets": len(keys),
        "stale_booklets": booklets_report,
        "occurrences_removed": sum(1 for o in occurrences if o.question_id not in protected),
        "questions_deleted": len(deletable),
        "published_deleted": sum(1 for qid in deletable if status_by_id.get(qid) == "published"),
        "questions_kept_because_of_history": sorted(protected),
        "deleted_question_ids": sorted(deletable),
    }
    if not apply:
        return result

    if deletable:
        # Another question may point at a deleted one as its duplicate.
        session.execute(
            update(Question)
            .where(Question.duplicate_of_id.in_(deletable))
            .values(duplicate_of_id=None, duplicate_confidence=None)
        )
    for occurrence in occurrences:
        if occurrence.question_id not in protected:
            session.delete(occurrence)
    session.flush()
    for question_id in sorted(deletable):
        question = session.get(Question, question_id)
        if question is not None:
            # Alternatives, assets, answer keys and remaining occurrences go
            # with it through the ORM cascade.
            session.delete(question)
    session.flush()

    for entry, (booklet, _year) in zip(booklets_report, stale, strict=True):
        keep_booklet = bool(entry["kept_because_of_history"])
        session.add(
            AuditLog(
                actor=ACTOR,
                action="booklet.prune",
                entity_type="exam_booklet",
                entity_id=booklet.id,
                old_value={
                    "stable_key": booklet.stable_key,
                    "occurrences": entry["occurrences"],
                    "questions_only_here": entry["questions_only_here"],
                    "published_only_here": entry["published_only_here"],
                    "deleted_question_ids": sorted(
                        {o.question_id for o in occurrences if o.booklet_id == booklet.id} & deletable
                    ),
                },
                new_value={
                    "booklet_deleted": not keep_booklet,
                    "kept_because_of_history": entry["kept_because_of_history"],
                    "reason": "booklet no longer listed in the catalogue",
                },
            )
        )
        if not keep_booklet:
            session.delete(booklet)
    session.flush()
    return result
