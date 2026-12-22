"""Join the copies of a question that is stored more than once.

A question is printed in the booklet of every colour, each time under another
number, and is stored once with one occurrence per booklet. The booklets are
matched by the hash of the text, so anything of the page that leaked into the
text of one colour only - its barcode, the number in its footer - made that
colour store a copy of its own. ``refresh-text`` cleans the copies where they
are, which leaves the same question under several ids.

Here one of the copies stays and takes over the occurrences and the history of
the others. The ids of the others become aliases, so whoever stored one still
reaches the question.

Only copies that every booklet agrees about are joined. The rest is left alone
and reported, because joining two different questions would destroy one of them.
"""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from app.models.entities import (
    AuditLog,
    Exam,
    Question,
    QuestionAlias,
    QuestionAttempt,
    QuestionDiscipline,
    QuestionOccurrence,
    QuestionSkill,
    QuestionTopic,
    QuestionVersion,
)
from importer.question_history import HISTORY_MODELS

ACTOR = "duplicate-merge"

DECIDED_BY_REVIEW = {"approved", "rejected"}

# With less text than this, two questions made of figures could read the same.
MIN_IDENTIFYING_TEXT = 100

# Tables that hold one row per question and, say, participant.
ONE_ROW_PER = {
    QuestionAttempt: "participant_hash",
    QuestionDiscipline: "discipline_id",
    QuestionTopic: "topic_id",
    QuestionSkill: "skill_id",
}


def _copies(session: Session, exam: Exam) -> list[list[Question]]:
    """The questions of an edition that share their text with another one."""
    edition = (Question.year == exam.year, Question.application == exam.application)
    repeated = select(Question.content_hash).where(*edition).group_by(Question.content_hash).having(func.count() > 1)
    groups: defaultdict[str, list[Question]] = defaultdict(list)
    for question in session.scalars(
        select(Question)
        .where(*edition, Question.content_hash.in_(repeated))
        .options(
            selectinload(Question.alternatives),
            selectinload(Question.assets),
            selectinload(Question.answer_keys),
            selectinload(Question.occurrences).selectinload(QuestionOccurrence.booklet),
        )
        .order_by(Question.created_at, Question.id)
    ):
        groups[question.content_hash].append(question)
    return list(groups.values())


def _objection(copies: list[Question]) -> str | None:
    """Why these may not be one question, if there is any reason to think so."""
    occurrences = [occurrence for question in copies for occurrence in question.occurrences]
    text = [copies[0].statement_plain_text, *(a.text_plain for a in copies[0].alternatives)]
    letters = {o.official_letter for o in occurrences} | {
        key.letter for question in copies for key in question.answer_keys if key.is_official
    }
    if len("".join(part or "" for part in text)) < MIN_IDENTIFYING_TEXT:
        return "too little text to tell them apart"
    # Every booklet of a day holds the whole exam: two questions would both be there.
    if len({o.booklet_id for o in occurrences}) < len(occurrences):
        return "printed under two numbers of the same booklet"
    if len({o.booklet.day for o in occurrences}) > 1:
        return "printed on different days"
    if len({question.area_id for question in copies}) > 1:
        return "filed under different areas"
    if len(letters - {None}) > 1:
        return "their answer keys differ"
    if len({question.cancelled for question in copies}) > 1:
        return "cancelled in some booklets only"
    if len({question.review_status for question in copies} & DECIDED_BY_REVIEW) > 1:
        return "review decided differently about them"
    return None


def _order_to_stay(question: Question, with_history: set[str]) -> tuple:
    """The copy to keep sorts first: the one people worked on, then the most complete."""
    without_content = sum(1 for a in question.alternatives if a.asset_id is None and not (a.text_plain or "").strip())
    return (
        question.review_status not in DECIDED_BY_REVIEW,
        question.id not in with_history,
        question.status != "published",
        without_content,
        question.text_recovery is not None,
        -sum((asset.width or 0) * (asset.height or 0) for asset in question.assets),
        question.created_at,
        question.id,
    )


def _weight(row) -> tuple:
    """Of two rows that say the same thing about a question, the heavier one stays."""
    return (
        bool(getattr(row, "is_official", False)),
        bool(getattr(row, "verified", False)),
        getattr(row, "confidence_score", None) or 0.0,
        row.updated_at,
    )


def _move_history(session: Session, copy: Question, kept: Question) -> dict[str, int]:
    """Hand the history of a copy over, and return how many rows each table had."""
    found: dict[str, int] = {}
    for model in HISTORY_MODELS:
        own = select(model).order_by(model.created_at, model.id)
        rows = session.scalars(own.where(model.question_id == copy.id)).all()
        if not rows:
            continue
        found[model.__tablename__] = len(rows)
        already = session.scalars(own.where(model.question_id == kept.id)).all()
        if model is QuestionVersion:
            last = max((row.version for row in already), default=0)
            for version, row in enumerate(rows, start=last + 1):
                row.version = version
        elif model in ONE_ROW_PER:
            column = ONE_ROW_PER[model]
            rivals = {getattr(row, column): row for row in already}
            for row in list(rows):
                rival = rivals.get(getattr(row, column))
                if rival is None:
                    continue
                lighter = row if _weight(row) <= _weight(rival) else rival
                session.delete(lighter)
                if lighter is row:
                    rows.remove(row)
            session.flush()
        for row in rows:
            row.question_id = kept.id
        session.flush()
    return found


def _printed(question: Question) -> list[str]:
    return sorted(f"{o.booklet.stable_key} Q{o.number}" for o in question.occurrences)


def _what_only_the_copy_had(copy: Question, kept: Question) -> dict:
    """Same text does not mean same accents, and its figures may be another rendering."""
    differs: dict = {}
    if copy.statement_plain_text != kept.statement_plain_text:
        differs["statement"] = copy.statement_plain_text
    texts = {a.letter: a.text_plain for a in kept.alternatives}
    alternatives = {a.letter: a.text_plain for a in copy.alternatives if a.text_plain != texts.get(a.letter)}
    if alternatives:
        differs["alternatives"] = alternatives
    hashes = {asset.hash for asset in kept.assets}
    assets = [asset.storage_key for asset in copy.assets if asset.hash not in hashes]
    if assets:
        differs["assets"] = assets
    return differs


def _join(session: Session, copy: Question, kept: Question, *, has_history: bool) -> None:
    record = {
        "printed": _printed(copy),
        "status": copy.status,
        "review_status": copy.review_status,
        **_what_only_the_copy_had(copy, kept),
    }
    if has_history:
        record["history"] = _move_history(session, copy, kept)
    for occurrence in list(copy.occurrences):
        occurrence.question = kept
    if not any(key.is_official for key in kept.answer_keys):
        for key in [key for key in copy.answer_keys if key.is_official]:
            key.question = kept
    if kept.cancelled_source_document_id is None:
        kept.cancelled_source_document_id = copy.cancelled_source_document_id
    session.flush()

    session.execute(update(QuestionAlias).where(QuestionAlias.question_id == copy.id).values(question_id=kept.id))
    session.execute(update(Question).where(Question.duplicate_of_id == copy.id).values(duplicate_of_id=kept.id))
    if kept.duplicate_of_id in {copy.id, kept.id}:
        kept.duplicate_of_id = None
        kept.duplicate_confidence = None
    session.add(QuestionAlias(old_id=copy.id, question_id=kept.id))
    session.add(
        AuditLog(
            actor=ACTOR,
            action="question.merge",
            entity_type="question",
            entity_id=copy.id,
            old_value=record,
            new_value={"question_id": kept.id, "reason": "same text, day, area and answer in other booklets"},
        )
    )
    session.flush()
    # What moved is no longer the copy's: read again what is left to delete with it.
    session.expire(copy)
    session.delete(copy)
    session.flush()


def replace_question(session: Session, old: Question, new: Question) -> None:
    """Let the question a booklet prints now stand for the one it used to give.

    A better extractor reads another text and so stores another question. What
    people did with the old one, and its id, go over to the new one.
    """
    record = {"content_hash": old.content_hash, "status": old.status, "statement": old.statement_plain_text}
    history = _move_history(session, old, new)
    if history:
        record["history"] = history
    session.execute(update(QuestionAlias).where(QuestionAlias.question_id == old.id).values(question_id=new.id))
    session.execute(update(Question).where(Question.duplicate_of_id == old.id).values(duplicate_of_id=None))
    session.add(QuestionAlias(old_id=old.id, question_id=new.id))
    session.add(
        AuditLog(
            actor="import",
            action="question.supersede",
            entity_type="question",
            entity_id=old.id,
            old_value=record,
            new_value={"question_id": new.id, "reason": "the same place of the booklet reads differently now"},
        )
    )
    session.flush()
    session.expire(old)
    session.delete(old)
    session.flush()


def merge_edition(session: Session, exam: Exam, *, apply: bool = False) -> dict:
    """Report, and with ``apply`` join, the repeated questions of one edition.

    The caller owns the transaction.
    """
    groups = _copies(session, exam)
    ids = [question.id for copies in groups for question in copies]
    with_history = {
        question_id
        for model in HISTORY_MODELS
        for question_id in session.scalars(select(model.question_id).where(model.question_id.in_(ids)).distinct())
    }

    joined_groups = joined = 0
    left_alone = []
    for copies in groups:
        reason = _objection(copies)
        if reason is not None:
            left_alone.append(
                {
                    "question_ids": [question.id for question in copies],
                    "printed": sorted(place for question in copies for place in _printed(question)),
                    "reason": reason,
                }
            )
            continue
        kept, *others = sorted(copies, key=lambda question: _order_to_stay(question, with_history))
        joined_groups += 1
        joined += len(others)
        if apply:
            for copy in others:
                _join(session, copy, kept, has_history=copy.id in with_history)

    return {
        "edition": f"{exam.year} {exam.application}",
        "applied": apply,
        "repeated_questions": joined_groups,
        "copies_joined": joined,
        "left_alone": left_alone,
    }
