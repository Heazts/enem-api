"""Coverage report tests.

The report exists to answer "do we have every ENEM question, and does it work?"
Attributing a gap to the wrong cause is worse than not reporting it, because it
sends the next investigation down the wrong path — the first version blamed a
vague "other" bucket for questions whose alternatives were undecodable.
"""

from __future__ import annotations

from importer.coverage import YearCoverage, _blocking_reason

READABLE = "Enunciado perfeitamente legível e suficientemente longo para validar."
GLYPH_IDS = "\x0f\x10\x0b\x0c\x04\x0b\x17\x03\x10\x0b\x03\x16\x0cB\x16\x0c\x08\x0b\x03"


def test_undecodable_statement_is_named_as_such():
    assert _blocking_reason(GLYPH_IDS, "a|b|c|d|e", 5, 1, False) == "undecodable"


def test_undecodable_alternatives_are_not_filed_under_other():
    """A maths question can read fine and answer in glyph ids.

    Its formulas are typeset in the subsetted font, so the statement is clean
    and the five alternatives are unreadable.
    """
    assert _blocking_reason(READABLE, "ܵ ൌ݇ ǤܾǤ݀|ܵ ൌܾ Ǥ݀|ൌ݇|ܵ ൌ|ܵ", 5, 1, False) == "undecodable"


def test_missing_answer_key_is_distinguished_from_a_bad_extraction():
    assert _blocking_reason(READABLE, "a|b|c|d|e", 5, 0, False) == "no_answer_key"
    assert _blocking_reason(READABLE, "a|b|c", 3, 1, False) == "incomplete"
    assert _blocking_reason("curto", "a|b|c|d|e", 5, 1, False) == "incomplete"


def test_cancelled_with_a_key_is_its_own_cause():
    """INEP annulled the question after publishing a key for it.

    Holding it back is correct - no letter is right any more - so it must not
    be reported as a defect in the extraction.
    """
    assert _blocking_reason(READABLE, "a|b|c|d|e", 5, 1, True) == "cancelled_with_key"


def test_a_cancelled_question_without_a_key_is_not_a_missing_key():
    assert _blocking_reason(READABLE, "a|b|c|d|e", 5, 0, True) == "other"


def test_a_publishable_looking_question_falls_through_to_other():
    """Anything left is a real unknown and must stay visible as one."""
    assert _blocking_reason(READABLE, "a|b|c|d|e", 5, 1, False) == "other"


def test_year_is_not_complete_when_catalogued_booklets_are_missing():
    coverage = YearCoverage(
        year=2025,
        catalogued_booklets=8,
        imported_booklets=1,
        questions=10,
        published=10,
    )

    assert coverage.status == "parcial (cadernos ausentes)"


def test_report_surfaces_a_broken_year_catalog(clean_db, tmp_path, monkeypatch):
    import importer.coverage as coverage_module

    def broken_catalog(year, *, metadata_dir):
        raise ValueError(f"invalid metadata for {year}")

    monkeypatch.setattr(coverage_module, "available_years", lambda metadata_dir: [2004])
    monkeypatch.setattr(coverage_module, "load_year", broken_catalog)

    rows = coverage_module.collect(clean_db, metadata_dir=tmp_path)
    year = next(row for row in rows if row.year == 2004)

    assert year.status == "erro no catálogo"
    assert year.catalog_error == "ValueError: invalid metadata for 2004"


def test_report_renders_from_a_real_session(clean_db):
    """The command must run against a database, not just its helper."""
    from importer.coverage import render

    output = render(clean_db)
    assert "COBERTURA DO ENEM" in output
    assert "1998" in output and "2025" in output
    assert "Bloqueios agregados" in output


def test_collect_detects_undecodable_alternative_text(seeded, clean_db, tmp_path):
    from sqlalchemy import select

    from app.models.entities import QuestionAlternative
    from importer.coverage import collect

    question = seeded["questions"][0]
    question.status = "needs_review"
    alternative = clean_db.scalar(
        select(QuestionAlternative).where(
            QuestionAlternative.question_id == question.id,
            QuestionAlternative.letter == "A",
        )
    )
    alternative.text_plain = GLYPH_IDS
    clean_db.flush()

    year = next(row for row in collect(clean_db, metadata_dir=tmp_path) if row.year == question.year)

    assert year.blocked_undecodable == 1
