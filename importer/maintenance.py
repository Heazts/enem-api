"""Keep the database in step with the catalogue.

The catalogue (``data/metadata/<year>.json``) is the list of official booklets
the project imports. When it changes - an older version named the 2016 second
application differently, for example - booklets imported under the old names
stay in the database with their occurrences, so their questions keep being
served with provenance that no longer matches any catalogued document.

Removing them is deliberate and audited: the default run only reports what
would go, ``apply=True`` deletes it and writes one audit entry per booklet.

A booklet whose exam PDF is still catalogued, only under another key, was
renamed rather than dropped - 2016's second application was filed as "regular"
until the discovery learnt to read "2ª aplicação". ``rekey_renamed_booklets``
moves such a booklet to its catalogued key and application in place, so its
questions keep their ids; ``prune_stale_booklets`` leaves those booklets alone.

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
    QuestionAsset,
    QuestionAttempt,
    QuestionDiscipline,
    QuestionOccurrence,
    QuestionReport,
    QuestionSkill,
    QuestionSolution,
    QuestionStatistic,
    QuestionTopic,
    QuestionVersion,
    SourceDocument,
)
from importer.catalog import DEFAULT_METADATA_DIR, available_years, load_year
from importer.pipeline import BookletTarget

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


def catalogued_targets(metadata_dir: Path = DEFAULT_METADATA_DIR) -> tuple[list[BookletTarget], set[int]]:
    targets: list[BookletTarget] = []
    readable: set[int] = set()
    for year in available_years(metadata_dir):
        try:
            targets.extend(load_year(year, metadata_dir=metadata_dir))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        readable.add(year)
    return targets, readable


def _stale_booklets(session: Session, keys: set[str], readable_years: set[int]) -> list[tuple[ExamBooklet, int]]:
    rows = session.execute(
        select(ExamBooklet, Exam.year).join(Exam, Exam.id == ExamBooklet.exam_id).order_by(ExamBooklet.stable_key)
    ).all()
    return [(booklet, year) for booklet, year in rows if year in readable_years and booklet.stable_key not in keys]


def _renames(session: Session, metadata_dir: Path) -> tuple[list[tuple[ExamBooklet, BookletTarget]], list[dict]]:
    """Stale booklets whose single exam PDF is catalogued under another key.

    Returns the renames and the booklets that look renamed but cannot be moved
    safely (the new key is already taken, or the PDF is catalogued twice).
    """
    targets, readable_years = catalogued_targets(metadata_dir)
    keys = {target.stable_key for target in targets}
    by_prova: dict[tuple[int, str], list[BookletTarget]] = {}
    for target in targets:
        if target.prova_url:
            by_prova.setdefault((target.year, target.prova_url), []).append(target)
    existing_keys = set(session.scalars(select(ExamBooklet.stable_key)))

    renames: list[tuple[ExamBooklet, BookletTarget]] = []
    blocked: list[dict] = []
    for booklet, year in _stale_booklets(session, keys, readable_years):
        urls = set(
            session.scalars(
                select(SourceDocument.url)
                .join(QuestionOccurrence, QuestionOccurrence.source_document_id == SourceDocument.id)
                .where(QuestionOccurrence.booklet_id == booklet.id)
                .distinct()
            )
        )
        if len(urls) != 1:
            continue
        candidates = by_prova.get((year, urls.pop()), [])
        if len(candidates) != 1:
            if candidates:
                blocked.append({"stable_key": booklet.stable_key, "reason": "exam PDF catalogued more than once"})
            continue
        target = candidates[0]
        if target.stable_key in existing_keys:
            blocked.append(
                {"stable_key": booklet.stable_key, "reason": f"{target.stable_key} already exists in the database"}
            )
            continue
        renames.append((booklet, target))
    return renames, blocked


def rekey_renamed_booklets(
    session: Session,
    *,
    apply: bool = False,
    metadata_dir: Path = DEFAULT_METADATA_DIR,
) -> dict:
    """Move renamed booklets to their catalogued key and application, in place.

    The booklet keeps its id and its occurrences; when the application changes
    it moves to that application's exam (created if needed) and its questions
    take the new application, keeping their ids. Nothing is applied when a
    question is also printed in a booklet that stays behind, or when the new
    application already holds a question with the same content hash: both mean
    the move would merge or split questions, which a human must decide.

    The caller owns the transaction.
    """
    renames, blocked = _renames(session, metadata_dir)
    moved_ids = {booklet.id for booklet, _ in renames}
    plan = []
    problems: list[dict] = list(blocked)
    for booklet, target in renames:
        exam = session.get(Exam, booklet.exam_id)
        question_ids = set(
            session.scalars(select(QuestionOccurrence.question_id).where(QuestionOccurrence.booklet_id == booklet.id))
        )
        changes_application = exam.application != target.application
        if changes_application and question_ids:
            shared = set(
                session.scalars(
                    select(QuestionOccurrence.question_id).where(
                        QuestionOccurrence.question_id.in_(question_ids),
                        QuestionOccurrence.booklet_id.not_in(moved_ids),
                    )
                )
            )
            if shared:
                problems.append(
                    {
                        "stable_key": booklet.stable_key,
                        "reason": "questions also printed in a booklet that keeps the old application",
                        "question_ids": sorted(shared),
                    }
                )
            hashes = set(session.scalars(select(Question.content_hash).where(Question.id.in_(question_ids))))
            clashes = set(
                session.scalars(
                    select(Question.id).where(
                        Question.year == target.year,
                        Question.application == target.application,
                        Question.content_hash.in_(hashes),
                        Question.id.not_in(question_ids),
                    )
                )
            )
            if clashes:
                problems.append(
                    {
                        "stable_key": booklet.stable_key,
                        "reason": f"{target.application} already holds questions with the same content",
                        "question_ids": sorted(clashes),
                    }
                )
        plan.append(
            {
                "from": booklet.stable_key,
                "to": target.stable_key,
                "application": [exam.application, target.application],
                "questions": len(question_ids),
                "_booklet": booklet,
                "_target": target,
                "_question_ids": question_ids if changes_application else set(),
            }
        )

    result = {
        "applied": False,
        "renames": [{k: v for k, v in item.items() if not k.startswith("_")} for item in plan],
        "problems": problems,
    }
    if not apply or problems or not plan:
        return result

    exams: dict[tuple[int, str], Exam] = {}
    for item in plan:
        booklet, target = item["_booklet"], item["_target"]
        key = (target.year, target.application)
        exam = exams.get(key) or session.scalar(
            select(Exam).where(Exam.year == target.year, Exam.application == target.application)
        )
        if exam is None:
            exam = Exam(
                year=target.year,
                application=target.application,
                application_label=target.application_label,
                source_page_url=target.source_page_url,
            )
            session.add(exam)
            session.flush()
        exams[key] = exam
        old_value = {"stable_key": booklet.stable_key, "exam_id": booklet.exam_id}
        booklet.stable_key = target.stable_key
        booklet.exam_id = exam.id
        booklet.day = target.day
        booklet.booklet_number = target.booklet_number
        booklet.color = target.color
        booklet.label = target.label
        booklet.is_accessible = target.is_accessible
        for question_id in sorted(item["_question_ids"]):
            question = session.get(Question, question_id)
            if question is not None:
                question.application = target.application
        session.add(
            AuditLog(
                actor=ACTOR,
                action="booklet.rekey",
                entity_type="exam_booklet",
                entity_id=booklet.id,
                old_value=old_value,
                new_value={
                    "stable_key": target.stable_key,
                    "exam_id": exam.id,
                    "application": target.application,
                    "questions_moved": sorted(item["_question_ids"]),
                    "reason": "exam PDF is catalogued under this key",
                },
            )
        )
    session.flush()
    result["applied"] = True
    return result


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
    # A renamed booklet is moved by rekey_renamed_booklets, never deleted here:
    # deleting it would give its questions new ids on the next import.
    renamed = {booklet.id: target.stable_key for booklet, target in _renames(session, metadata_dir)[0]}
    stale = [
        (booklet, year) for booklet, year in _stale_booklets(session, keys, readable_years) if booklet.id not in renamed
    ]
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
        "renamed_booklets_skipped": sorted(renamed.values()),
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


def prune_unused_assets(session: Session, assets_dir: Path, *, apply: bool = False) -> dict:
    """Report, and with ``apply`` delete, the image files no question uses.

    An import that attaches other images to a question, and the joining of two
    copies of one, drop rows but leave their files behind. Any of those files can
    be had again by importing its booklet.
    """
    in_use = {key.strip("/") for key in session.scalars(select(QuestionAsset.storage_key)) if key}
    if not in_use:
        raise ValueError("no question of this database has an image; refusing to call every file unused")

    root = assets_dir.resolve()
    unused = {
        path: path.stat().st_size
        for path in sorted((root / "questions").rglob("*"))
        if path.is_file() and path.relative_to(root).as_posix() not in in_use
    }
    by_year: dict[str, int] = {}
    for path in unused:
        year = path.relative_to(root).parts[1]
        by_year[year] = by_year.get(year, 0) + 1
    if apply:
        for path in unused:
            path.unlink()
        for folder in sorted((root / "questions").rglob("*"), reverse=True):
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
    return {
        "applied": apply,
        "files_in_use": len(in_use),
        "unused_files": len(unused),
        "unused_megabytes": round(sum(unused.values()) / 1e6, 1),
        "unused_by_year": by_year,
    }
