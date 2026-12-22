"""Bring stored questions up to what the extractor reads today, keeping their ids.

A question is identified by the hash of its text, so an improvement to the
parser changes the identity of every question it corrects. A plain re-import
then stores the corrected text as a new question and drops the old one, and with
it the id that clients, attempts, reports and review versions refer to.

This pass goes the other way round. It reads the exam PDFs again, finds each
stored question where it is printed - booklet, number and language, none of
which depend on the text - and corrects it in place. A later re-import finds the
question under its new hash.

Some questions are left alone and reported instead: those that are not found
where they were printed, those whose booklets no longer agree on the text, those
whose set of alternatives changed (their figures have to be paired again, which
only an import does) and those whose text no longer matches its hash, because
only a correction made outside the importer explains that.

Questions of one edition can end up with the same text. The page barcode, for
one, names the colour of the booklet, so while it leaked into the text each
colour had its own copy of the question. Such copies are counted, not merged:
merging gives up the ids of all but one of them.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.entities import (
    AnswerKey,
    AuditLog,
    Exam,
    ExamBooklet,
    Question,
    QuestionOccurrence,
    SourceDocument,
)
from importer.extractors.question_extractor import ExtractedQuestion, QuestionExtractor, content_hash
from importer.parsers.pdf_document import PdfDocumentParser
from importer.validators.question_validator import QuestionCandidate, QuestionValidator, ValidationResult

ACTOR = "text-refresh"

# A review decision about the question outlives a correction of its text.
DECIDED_BY_REVIEW = {"approved", "rejected"}

ReadBooklet = Callable[[str], list[ExtractedQuestion]]


def read_booklet(path: str) -> list[ExtractedQuestion]:
    """The questions of an exam PDF, text only."""
    parsed = PdfDocumentParser().parse(path, extract_images=False)
    return QuestionExtractor(attach_images=False).extract(parsed)


def _read_edition(session: Session, exam: Exam, read: ReadBooklet) -> dict[tuple[str, int, str], ExtractedQuestion]:
    """What the extractor reads today at each (booklet id, number, language).

    A place that yields two different texts is left out: there is no telling
    which of them the stored question is.
    """
    documents = session.execute(
        select(ExamBooklet.id, SourceDocument.local_path, ExamBooklet.stable_key)
        .join(QuestionOccurrence, QuestionOccurrence.booklet_id == ExamBooklet.id)
        .join(SourceDocument, SourceDocument.id == QuestionOccurrence.source_document_id)
        .where(ExamBooklet.exam_id == exam.id, SourceDocument.local_path.is_not(None))
        .distinct()
        .order_by(ExamBooklet.stable_key)
    ).all()
    found: dict[tuple[str, int, str], ExtractedQuestion] = {}
    ambiguous: set[tuple[str, int, str]] = set()
    for booklet_id, path, _ in documents:
        for reading in read(path):
            place = (booklet_id, reading.number, reading.language)
            first = found.setdefault(place, reading)
            if first.content_hash(exam.year) != reading.content_hash(exam.year):
                ambiguous.add(place)
    return {place: reading for place, reading in found.items() if place not in ambiguous}


def _stored_alternatives(question: Question) -> dict[str, str]:
    return {a.letter: a.text_plain or "" for a in sorted(question.alternatives, key=lambda a: a.position)}


def _closest(question: Question, readings: list[ExtractedQuestion]) -> ExtractedQuestion:
    """The reading that adds least to the stored text.

    The hash ignores accents and case, and those can differ between booklets
    even though every reading has the same hash. Between equals, a text read
    directly wins over the same text recovered through its glyph names.
    """
    stored = " ".join([question.statement_plain_text or "", *_stored_alternatives(question).values()])
    words = Counter(stored.split())

    def distance(reading: ExtractedQuestion) -> tuple[int, bool]:
        text = " ".join([reading.statement, *(a.text for a in reading.alternatives)])
        return (Counter(text.split()) - words).total(), reading.text_recovered

    return min(readings, key=distance)


def _validate(
    question: Question, reading: ExtractedQuestion, official: str | None, validator: QuestionValidator
) -> ValidationResult:
    """The verdict an import would reach on the corrected text."""
    figures = {a.letter for a in question.alternatives if a.asset_id is not None}
    occurrence = question.occurrences[0]
    return validator.validate(
        QuestionCandidate(
            number=occurrence.number,
            year=question.year,
            language=question.language,
            statement=reading.statement,
            alternative_letters=[a.letter for a in reading.alternatives],
            alternative_texts=[a.text for a in reading.alternatives],
            alternative_has_image=[a.letter in figures for a in reading.alternatives],
            official_answer=official,
            answer_conflict=len({o.official_letter for o in question.occurrences if o.official_letter}) > 1,
            cancelled=question.cancelled,
            source_document_id=occurrence.source_document_id,
            source_page=occurrence.page,
            exam_present=True,
            area_present=question.area_id is not None,
            parse_warnings=list(reading.parse_warnings),
        )
    )


def _correct(question: Question, reading: ExtractedQuestion, verdict: ValidationResult) -> AuditLog:
    """Write the reading into the question and return the record of what changed."""
    old: dict = {"content_hash": question.content_hash, "status": question.status}
    if question.statement_plain_text != reading.statement:
        old["statement"] = question.statement_plain_text
        question.statement_plain_text = reading.statement
    question.content_hash = reading.content_hash(question.year)
    question.raw_text = reading.raw_text
    question.has_source_text = "Disponível em" in reading.raw_text
    question.extraction_confidence = reading.extraction_confidence
    question.text_recovery = "glyph-names" if reading.text_recovered else None

    texts = {a.letter: a.text or None for a in reading.alternatives}
    for alternative in question.alternatives:
        if alternative.text_plain != texts[alternative.letter]:
            old.setdefault("alternatives", {})[alternative.letter] = alternative.text_plain
            alternative.text_plain = texts[alternative.letter]

    if question.review_status not in DECIDED_BY_REVIEW:
        question.status = verdict.status
        question.data_quality_score = verdict.quality_score
        question.review_reasons = [issue.code for issue in verdict.blocking_issues] or None

    new: dict = {"content_hash": question.content_hash, "status": question.status}
    if "statement" in old:
        new["statement"] = question.statement_plain_text
    if "alternatives" in old:
        new["alternatives"] = {letter: texts[letter] for letter in old["alternatives"]}
    return AuditLog(
        actor=ACTOR,
        action="question.refresh_text",
        entity_type="question",
        entity_id=question.id,
        old_value=old,
        new_value=new,
    )


def refresh_edition(session: Session, exam: Exam, *, apply: bool = False, read: ReadBooklet = read_booklet) -> dict:
    """Report, and with ``apply`` correct, the questions of one edition.

    The caller owns the transaction.
    """
    readings = _read_edition(session, exam, read)
    booklet_keys = dict(
        session.execute(select(ExamBooklet.id, ExamBooklet.stable_key).where(ExamBooklet.exam_id == exam.id)).all()
    )
    questions = session.scalars(
        select(Question)
        .where(Question.year == exam.year, Question.application == exam.application)
        .options(selectinload(Question.alternatives), selectinload(Question.occurrences))
        .order_by(Question.id)
    ).all()
    official = {
        (question_id, language): letter
        for question_id, language, letter in session.execute(
            select(AnswerKey.question_id, AnswerKey.language, AnswerKey.letter)
            .join(Question, Question.id == AnswerKey.question_id)
            .where(
                Question.year == exam.year,
                Question.application == exam.application,
                AnswerKey.is_official.is_(True),
            )
        )
    }

    validator = QuestionValidator()
    hashes: Counter[str] = Counter()
    status_changes: Counter[str] = Counter()
    figures_to_pair: list[dict] = []
    left_alone: list[dict] = []
    updated = 0
    for question in questions:
        places = sorted((booklet_keys[o.booklet_id], o.number, o.booklet_id) for o in question.occurrences)
        found = [readings.get((booklet_id, number, question.language)) for _, number, booklet_id in places]
        targets = {reading.content_hash(exam.year) for reading in found if reading is not None}
        stored = _stored_alternatives(question)

        reason = None
        if not found or None in found:
            reason = "not found where it is printed"
        elif len(targets) > 1:
            reason = "its booklets read differently"
        elif question.content_hash not in targets:
            stored_hash = content_hash(
                exam.year, question.language, question.statement_plain_text or "", list(stored.values())
            )
            if stored_hash != question.content_hash:
                reason = "its text was corrected outside the importer"
            elif list(stored) != [a.letter for a in found[0].alternatives]:
                reason = "its set of alternatives changed; import the booklet again"
        if reason is not None:
            printed = [f"{key} Q{number}" for key, number, _ in places]
            left_alone.append({"question_id": question.id, "printed": printed, "reason": reason})
        if reason is not None or question.content_hash in targets:
            hashes[question.content_hash] += 1
            continue

        reading = _closest(question, found)
        verdict = _validate(question, reading, official.get((question.id, question.language)), validator)
        updated += 1
        hashes[reading.content_hash(exam.year)] += 1
        if verdict.status != question.status and question.review_status not in DECIDED_BY_REVIEW:
            status_changes[f"{question.status} -> {verdict.status}"] += 1
        emptied = [a.letter for a in reading.alternatives if stored[a.letter].strip() and not a.text]
        if emptied:
            key, number, _ = places[0]
            figures_to_pair.append({"question_id": question.id, "printed": f"{key} Q{number}", "letters": emptied})
        if apply:
            session.add(_correct(question, reading, verdict))

    if apply:
        session.flush()
    copies = [count for count in hashes.values() if count > 1]
    return {
        "edition": f"{exam.year} {exam.application}",
        "applied": apply,
        "questions": len(questions),
        "updated": updated,
        "status_changes": dict(status_changes),
        # Same text under more than one id, in how many groups of how many.
        "identical": {"groups": len(copies), "questions": sum(copies)},
        # The only text of these alternatives was furniture: they are figures,
        # and an import of the booklet pairs them with their images.
        "figures_to_pair": figures_to_pair,
        "left_alone": left_alone,
    }
