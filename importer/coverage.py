"""Coverage report: what the ENEM published, what we hold, and what is missing.

Answers one question honestly: *for every ENEM edition, do we have the
questions, and do they work?* Nothing here is estimated. Every number is read
either from the discovered catalogue (what INEP publishes) or from the database
(what was actually imported and validated), and every gap is attributed to a
concrete cause rather than left as a rounding difference.

The exam changed shape twice, so a single "expected" number would be wrong:

* 1998-2008 - one day, 63 questions, published as a single booklet.
* 2009 onwards - two days, 180 numbered questions.
* 2010 onwards - questions 1-5 of day 1 are printed twice, once for English and
  once for Spanish, so a full edition holds 185 *distinct* questions even though
  it is numbered to 180.

Rather than assert those totals from memory, the report derives what it can from
the catalogue and marks anything it cannot verify as unknown.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.entities import (
    AnswerKey,
    Exam,
    ExamBooklet,
    Question,
    QuestionAlternative,
    QuestionOccurrence,
)
from importer import text_quality
from importer.catalog import DEFAULT_METADATA_DIR, available_years, load_year

# ENEM ran every year from 1998. Anything inside this range with no data is a
# gap to explain, not a year that never happened.
FIRST_EDITION = 1998
logger = logging.getLogger(__name__)


@dataclass
class YearCoverage:
    year: int
    catalogued_booklets: int = 0
    catalogued_with_answers: int = 0
    imported_booklets: int = 0
    questions: int = 0
    published: int = 0
    blocked_undecodable: int = 0
    blocked_no_answer_key: int = 0
    blocked_incomplete: int = 0
    blocked_cancelled: int = 0
    blocked_answer_conflict: int = 0
    blocked_other: int = 0
    applications: list[str] = field(default_factory=list)
    catalog_error: str | None = None

    @property
    def publish_rate(self) -> float:
        return (self.published / self.questions) if self.questions else 0.0

    @property
    def status(self) -> str:
        if self.catalog_error:
            return "erro no catálogo"
        if self.catalogued_booklets == 0:
            return "sem arquivos na fonte"
        if self.imported_booklets == 0:
            return "catalogado, não importado"
        if self.imported_booklets < self.catalogued_booklets:
            return "parcial (cadernos ausentes)"
        if self.questions == 0:
            return "importado, sem questões extraídas"
        if self.publish_rate >= 0.95:
            return "completo"
        if self.publish_rate >= 0.5:
            return "parcial"
        return "bloqueado"


def _blocking_reason(
    statement: str | None,
    alternative_texts: str | None,
    alternatives: int,
    official_answers: int,
    cancelled: bool,
    *,
    undecodable_alternative: bool = False,
    review_reasons: list[str] | None = None,
) -> str:
    """Why one question is not publishable. First cause wins, most severe first.

    The alternatives are examined as well as the statement. A maths question can
    have a perfectly readable statement and five alternatives that are pure
    glyph ids - the formulas are typeset in the subsetted font - and attributing
    those to a vague "other" bucket hides the real cause.
    """
    if (
        text_quality.is_undecodable(statement)
        or undecodable_alternative
        or text_quality.is_undecodable(alternative_texts)
    ):
        return "undecodable"
    if not statement or len(statement.strip()) < 20 or alternatives != 5:
        return "incomplete"
    if cancelled and official_answers:
        # INEP annulled the question after publishing a key for it. Holding it
        # back is correct: no letter is right any more.
        return "cancelled_with_key"
    if official_answers == 0 and not cancelled:
        return "no_answer_key"
    if review_reasons and "ANSWER_CONFLICT" in review_reasons:
        # The keys of two booklet colours give different letters for the same
        # question, so neither can be trusted without a human check.
        return "answer_conflict"
    return "other"


def collect(session: Session, *, metadata_dir: Path = DEFAULT_METADATA_DIR) -> list[YearCoverage]:
    """Build the per-year picture from the catalogue and the database."""
    per_year: dict[int, YearCoverage] = {}

    catalogue_years = set(available_years(metadata_dir))
    last_year = max(catalogue_years) if catalogue_years else FIRST_EDITION
    for year in range(FIRST_EDITION, last_year + 1):
        per_year[year] = YearCoverage(year=year)

    for year in sorted(catalogue_years):
        try:
            targets = load_year(year, metadata_dir=metadata_dir)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            row = per_year.setdefault(year, YearCoverage(year=year))
            row.catalog_error = f"{type(exc).__name__}: {exc}"
            logger.warning("could not load catalogue for %s: %s", year, exc)
            continue
        row = per_year.setdefault(year, YearCoverage(year=year))
        row.catalogued_booklets = len(targets)
        row.catalogued_with_answers = sum(1 for t in targets if t.gabarito_url)
        row.applications = sorted({t.application for t in targets})

    booklets = session.execute(
        select(Exam.year, func.count(ExamBooklet.id))
        .join(ExamBooklet, ExamBooklet.exam_id == Exam.id)
        .group_by(Exam.year)
    ).all()
    for year, count in booklets:
        per_year.setdefault(year, YearCoverage(year=year)).imported_booklets = int(count)

    alternatives = (
        select(
            QuestionAlternative.question_id.label("qid"),
            func.count().label("total"),
        )
        .group_by(QuestionAlternative.question_id)
        .subquery()
    )
    undecodable_alternatives = {
        question_id
        for question_id, text in session.execute(
            select(QuestionAlternative.question_id, QuestionAlternative.text_plain).where(
                QuestionAlternative.text_plain.is_not(None)
            )
        )
        if text_quality.is_undecodable(text)
    }
    answers = (
        select(AnswerKey.question_id.label("qid"), func.count().label("total"))
        .where(AnswerKey.is_official.is_(True), AnswerKey.letter.is_not(None))
        .group_by(AnswerKey.question_id)
        .subquery()
    )
    rows = session.execute(
        select(
            Question.id,
            Question.year,
            Question.status,
            Question.cancelled,
            Question.statement_plain_text,
            func.coalesce(alternatives.c.total, 0),
            func.coalesce(answers.c.total, 0),
            Question.review_reasons,
        )
        .outerjoin(alternatives, alternatives.c.qid == Question.id)
        .outerjoin(answers, answers.c.qid == Question.id)
    ).all()

    for question_id, year, status, cancelled, statement, alt_count, answer_count, reasons in rows:
        row = per_year.setdefault(year, YearCoverage(year=year))
        row.questions += 1
        if status == "published":
            row.published += 1
            continue
        reason = _blocking_reason(
            statement,
            None,
            int(alt_count),
            int(answer_count),
            bool(cancelled),
            undecodable_alternative=question_id in undecodable_alternatives,
            review_reasons=reasons,
        )
        if reason == "undecodable":
            row.blocked_undecodable += 1
        elif reason == "no_answer_key":
            row.blocked_no_answer_key += 1
        elif reason == "incomplete":
            row.blocked_incomplete += 1
        elif reason == "cancelled_with_key":
            row.blocked_cancelled += 1
        elif reason == "answer_conflict":
            row.blocked_answer_conflict += 1
        else:
            row.blocked_other += 1

    return [per_year[year] for year in sorted(per_year)]


def exams_per_year(session: Session) -> dict[int, list[tuple[str, int, int, int]]]:
    """(application, day, published, needs_review) for every exam day held."""
    rows = session.execute(
        select(
            Exam.year,
            Exam.application,
            ExamBooklet.day,
            Question.status,
            func.count(func.distinct(Question.id)),
        )
        .select_from(Question)
        .join(QuestionOccurrence, QuestionOccurrence.question_id == Question.id)
        .join(ExamBooklet, ExamBooklet.id == QuestionOccurrence.booklet_id)
        .join(Exam, Exam.id == ExamBooklet.exam_id)
        .group_by(Exam.year, Exam.application, ExamBooklet.day, Question.status)
    ).all()

    grouped: dict[int, dict[tuple[str, int], dict[str, int]]] = {}
    for year, application, day, status, count in rows:
        bucket = grouped.setdefault(year, {}).setdefault((application, day), {})
        bucket[status] = int(count)

    return {
        year: [
            (application, day, counts.get("published", 0), counts.get("needs_review", 0))
            for (application, day), counts in sorted(days.items())
        ]
        for year, days in grouped.items()
    }


def render(session: Session) -> str:
    """Human-readable report. Reproduce with: python -m importer coverage."""
    rows = collect(session)
    lines: list[str] = []
    add = lines.append

    add("COBERTURA DO ENEM — o que a fonte publica, o que a base tem")
    add("=" * 112)
    add(
        f"{'ano':<6}{'cadernos':>9}{'gabarito':>10}{'import.':>9}{'questoes':>10}"
        f"{'public.':>9}{'taxa':>7}  {'fonte/lacuna'}"
    )
    add("-" * 112)

    totals = YearCoverage(year=0)
    for row in rows:
        totals.catalogued_booklets += row.catalogued_booklets
        totals.catalogued_with_answers += row.catalogued_with_answers
        totals.imported_booklets += row.imported_booklets
        totals.questions += row.questions
        totals.published += row.published
        totals.blocked_undecodable += row.blocked_undecodable
        totals.blocked_no_answer_key += row.blocked_no_answer_key
        totals.blocked_incomplete += row.blocked_incomplete
        totals.blocked_cancelled += row.blocked_cancelled
        totals.blocked_answer_conflict += row.blocked_answer_conflict
        totals.blocked_other += row.blocked_other

        gaps = []
        if row.blocked_undecodable:
            gaps.append(f"{row.blocked_undecodable} texto indecifravel")
        if row.blocked_no_answer_key:
            gaps.append(f"{row.blocked_no_answer_key} sem gabarito")
        if row.blocked_incomplete:
            gaps.append(f"{row.blocked_incomplete} incompleta")
        if row.blocked_cancelled:
            gaps.append(f"{row.blocked_cancelled} anulada")
        if row.blocked_answer_conflict:
            gaps.append(f"{row.blocked_answer_conflict} gabaritos divergentes")
        if row.blocked_other:
            gaps.append(f"{row.blocked_other} outro")
        missing_answer_keys = max(0, row.catalogued_booklets - row.catalogued_with_answers)
        if missing_answer_keys:
            gaps.append(f"{missing_answer_keys} caderno(s) sem gabarito catalogado")
        missing_booklets = max(0, row.catalogued_booklets - row.imported_booklets)
        if missing_booklets:
            gaps.append(f"{missing_booklets} cadernos não importados")
        if row.catalog_error:
            gaps.append(f"erro no catálogo: {row.catalog_error}")
        note = "; ".join(gaps) if gaps else row.status

        add(
            f"{row.year:<6}{row.catalogued_booklets:>9}{row.catalogued_with_answers:>10}"
            f"{row.imported_booklets:>9}{row.questions:>10}{row.published:>9}"
            f"{row.publish_rate:>6.0%}  {note}"
        )

    add("-" * 112)
    add(
        f"{'TOTAL':<6}{totals.catalogued_booklets:>9}{totals.catalogued_with_answers:>10}"
        f"{totals.imported_booklets:>9}{totals.questions:>10}{totals.published:>9}"
        f"{totals.publish_rate:>6.0%}"
    )
    add("")
    add("Bloqueios agregados:")
    add(f"  texto indecifravel (fonte sem mapa de caracteres): {totals.blocked_undecodable}")
    add(f"  sem gabarito oficial publicado                   : {totals.blocked_no_answer_key}")
    add(f"  extracao incompleta                              : {totals.blocked_incomplete}")
    add(f"  anulada pelo INEP apos publicar gabarito          : {totals.blocked_cancelled}")
    add(f"  gabaritos de cores diferentes divergem            : {totals.blocked_answer_conflict}")
    add(f"  outro                                            : {totals.blocked_other}")
    return "\n".join(lines)
