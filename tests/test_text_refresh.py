"""Correcting stored text without changing the ids of the questions.

All data here is synthetic and lives in the disposable test database.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.storage import LocalStorage
from app.models.entities import (
    AnswerKey,
    Area,
    AuditLog,
    Exam,
    ExamBooklet,
    Question,
    QuestionAlternative,
    QuestionOccurrence,
    Source,
    SourceDocument,
)
from importer.extractors.question_extractor import ExtractedAlternative, ExtractedQuestion, content_hash
from importer.pipeline import BookletTarget, ImportPipeline, ImportStats
from importer.text_refresh import refresh_edition

STATEMENT = "Enunciado sintético suficientemente longo para validar."
CLEAN = ["um.", "dois.", "três.", "quatro.", "cinco."]


def _reading(number: int, texts: list[str] = CLEAN, *, statement: str = STATEMENT) -> ExtractedQuestion:
    return ExtractedQuestion(
        number=number,
        language="pt-BR",
        statement=statement,
        alternatives=[
            ExtractedAlternative(letter=letter, text=text) for letter, text in zip("ABCDE", texts, strict=False)
        ],
        raw_text=statement,
        page_start=3,
        page_end=3,
        column=0,
        y_start=0.0,
        y_end=10.0,
    )


@pytest.fixture
def edition(clean_db):
    """An edition with one booklet per colour, each stored question printed where asked."""
    db = clean_db
    source = Source(organization="INEP", slug="inep-refresh-test", is_official=True)
    exam = Exam(year=2015, application="regular")
    area = Area(slug="ciencias-natureza", name="Ciências da Natureza e suas Tecnologias")
    db.add_all([source, exam, area])
    db.flush()
    booklets, documents = {}, {}
    for number, colour in enumerate(("azul", "amarelo"), start=1):
        key = f"ENEM-2015-REGULAR-D1-CD{number}-{colour.upper()}"
        booklets[colour] = ExamBooklet(exam_id=exam.id, day=1, booklet_number=number, color=colour, stable_key=key)
        documents[colour] = SourceDocument(
            source_id=source.id, url=f"https://example.invalid/{colour}.pdf", local_path=colour, kind="prova", year=2015
        )
    db.add_all([*booklets.values(), *documents.values()])
    db.flush()

    def store(last_alternative: str, places: dict[str, int], **columns) -> Question:
        texts = [*CLEAN[:4], last_alternative]
        question = Question(
            year=2015,
            application="regular",
            area_id=area.id,
            statement_plain_text=STATEMENT,
            content_hash=content_hash(2015, "pt-BR", STATEMENT, texts),
            **{"status": "published", **columns},
        )
        db.add(question)
        db.flush()
        for position, (letter, text) in enumerate(zip("ABCDE", texts, strict=True)):
            db.add(QuestionAlternative(question_id=question.id, letter=letter, text_plain=text, position=position))
        for colour, number in places.items():
            db.add(
                QuestionOccurrence(
                    question_id=question.id,
                    booklet_id=booklets[colour].id,
                    source_document_id=documents[colour].id,
                    number=number,
                    page=3,
                    official_letter="B",
                )
            )
        db.add(AnswerKey(question_id=question.id, language="pt-BR", letter="B", is_official=True))
        db.flush()
        return question

    yield db, exam, booklets, store
    db.rollback()
    db.query(AuditLog).delete()
    db.commit()


def _texts(db, question: Question) -> list[str | None]:
    db.expire_all()
    rows = select(QuestionAlternative.text_plain).where(QuestionAlternative.question_id == question.id)
    return list(db.scalars(rows.order_by(QuestionAlternative.position)))


def test_text_is_corrected_in_place_and_audited(edition):
    db, exam, _, store = edition
    question = store("cinco. 2015 *AZUL75SAB3*", {"azul": 7})
    question_id, before = question.id, question.content_hash
    alternative_ids = {a.letter: a.id for a in question.alternatives}
    printed = {"azul": [_reading(7)], "amarelo": []}

    dry = refresh_edition(db, exam, read=printed.__getitem__)
    assert (dry["updated"], dry["applied"]) == (1, False)
    assert _texts(db, question)[-1] == "cinco. 2015 *AZUL75SAB3*"

    report = refresh_edition(db, exam, apply=True, read=printed.__getitem__)

    assert (report["updated"], report["left_alone"], report["status_changes"]) == (1, [], {})
    assert _texts(db, question) == CLEAN
    assert db.scalars(select(Question.id)).all() == [question_id]
    assert question.content_hash == _reading(7).content_hash(2015) != before
    assert {a.letter: a.id for a in question.alternatives} == alternative_ids
    log = db.scalar(select(AuditLog).where(AuditLog.entity_id == question_id))
    assert log.old_value == {
        "content_hash": before,
        "status": "published",
        "alternatives": {"E": "cinco. 2015 *AZUL75SAB3*"},
    }
    assert log.new_value["alternatives"] == {"E": "cinco."}

    assert refresh_edition(db, exam, apply=True, read=printed.__getitem__)["updated"] == 0


def test_copies_that_become_identical_keep_their_ids(edition):
    """The barcode names the colour, so each booklet had its own copy of the question."""
    db, exam, _, store = edition
    blue = store("cinco. 2015 *AZUL75SAB3*", {"azul": 7})
    yellow = store("cinco. 2015 *AMAR75SAB4*", {"amarelo": 9})
    printed = {"azul": [_reading(7)], "amarelo": [_reading(9)]}

    report = refresh_edition(db, exam, apply=True, read=printed.__getitem__)

    assert report["updated"] == 2
    assert report["identical"] == {"groups": 1, "questions": 2}
    assert set(db.scalars(select(Question.id))) == {blue.id, yellow.id}
    assert _texts(db, blue) == _texts(db, yellow) == CLEAN


def test_text_corrected_by_a_reviewer_is_left_alone(edition):
    db, exam, _, store = edition
    question = store("cinco 2015", {"azul": 7})
    db.scalar(select(QuestionAlternative).where(QuestionAlternative.letter == "E")).text_plain = "cinco (corrigido)."
    db.flush()

    report = refresh_edition(db, exam, apply=True, read={"azul": [_reading(7)]}.__getitem__)

    assert report["updated"] == 0
    assert report["left_alone"][0]["reason"] == "its text was corrected outside the importer"
    assert _texts(db, question)[-1] == "cinco (corrigido)."


@pytest.mark.parametrize(
    ("yellow", "reason"),
    [
        ([_reading(9, [*CLEAN[:4], "outra."])], "its booklets read differently"),
        ([_reading(10)], "not found where it is printed"),
        ([_reading(9), _reading(9, statement=f"{STATEMENT} Bis.")], "not found where it is printed"),
    ],
)
def test_question_is_left_alone_when_its_booklets_do_not_settle_the_text(edition, yellow, reason):
    db, exam, _, store = edition
    question = store("cinco. 2015", {"azul": 7, "amarelo": 9})

    report = refresh_edition(db, exam, apply=True, read={"azul": [_reading(7)], "amarelo": yellow}.__getitem__)

    assert report["updated"] == 0
    assert report["left_alone"] == [
        {
            "question_id": question.id,
            "printed": ["ENEM-2015-REGULAR-D1-CD1-AZUL Q7", "ENEM-2015-REGULAR-D1-CD2-AMARELO Q9"],
            "reason": reason,
        }
    ]
    assert _texts(db, question)[-1] == "cinco. 2015"


def test_booklet_printed_twice_in_one_file_is_read_once(edition):
    """2016 PPL: the file repeats the whole booklet, so every number is read twice."""
    db, exam, _, store = edition
    question = store("cinco. 2015", {"azul": 7})

    report = refresh_edition(db, exam, apply=True, read={"azul": [_reading(7), _reading(7)]}.__getitem__)

    assert (report["updated"], report["left_alone"]) == (1, [])
    assert _texts(db, question) == CLEAN


def test_question_whose_alternative_was_only_furniture_goes_back_to_review(edition):
    """2024, day 2: "04 02" from the back cover stood in for the figure of alternative E."""
    db, exam, _, store = edition
    question = store("04 02", {"azul": 7})

    report = refresh_edition(db, exam, apply=True, read={"azul": [_reading(7, [*CLEAN[:4], ""])]}.__getitem__)

    assert report["figures_to_pair"] == [
        {"question_id": question.id, "printed": "ENEM-2015-REGULAR-D1-CD1-AZUL Q7", "letters": ["E"]}
    ]
    assert report["status_changes"] == {"published -> needs_review": 1}
    assert _texts(db, question)[-1] is None
    assert (question.status, question.review_reasons) == ("needs_review", ["EMPTY_ALTERNATIVE"])


def test_reading_that_needed_no_glyph_recovery_is_preferred(edition):
    """The same text read clean in one booklet and through glyph names in another."""
    db, exam, _, store = edition
    question = store("cinco. Rascunho", {"azul": 7, "amarelo": 9})
    recovered = replace(_reading(7), text_recovered=True)

    refresh_edition(db, exam, apply=True, read={"azul": [recovered], "amarelo": [_reading(9)]}.__getitem__)

    db.expire_all()
    assert _texts(db, question)[-1] == "cinco."
    assert question.text_recovery is None


def test_review_decision_outlives_the_correction(edition):
    db, exam, _, store = edition
    question = store("cinco. 2015", {"azul": 7}, status="rejected", review_status="rejected")

    report = refresh_edition(db, exam, apply=True, read={"azul": [_reading(7)]}.__getitem__)

    assert (report["updated"], report["status_changes"]) == (1, {})
    assert _texts(db, question) == CLEAN
    assert question.status == "rejected"


def test_reimport_updates_the_copy_printed_in_the_booklet(edition):
    """Two questions with the same text: the import of the yellow booklet must not take the blue one."""
    db, exam, booklets, store = edition
    store("cinco.", {"azul": 7})
    yellow = store("cinco.", {"amarelo": 9})
    pipeline = ImportPipeline(db, storage=LocalStorage(Path("data/assets"), "/assets"))
    target = BookletTarget(
        year=2015,
        application="regular",
        application_label=None,
        day=1,
        booklet_number=2,
        color="amarelo",
        label=None,
        stable_key=booklets["amarelo"].stable_key,
    )

    question = pipeline._upsert_question(
        extracted=_reading(9),
        target=target,
        booklet=booklets["amarelo"],
        prova_doc=db.scalar(select(SourceDocument).where(SourceDocument.local_path == "amarelo")),
        areas={},
        stats=ImportStats(booklet=target.stable_key),
    )

    assert question.id == yellow.id
    printed = select(QuestionOccurrence.question_id).where(QuestionOccurrence.booklet_id == booklets["amarelo"].id)
    assert db.scalars(printed).all() == [yellow.id]
