"""Shared test fixtures.

All fixtures build data explicitly in a temporary database. Nothing here ever
touches a production database, and no fabricated question is written anywhere
outside the test session.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import event

TEST_DB = Path(tempfile.gettempdir()) / "enem_api_tests.db"

# The schema fixture drops every table, so the test database is FORCED here
# rather than inherited. Using setdefault would let an exported DATABASE_URL
# point the suite at a real database and wipe it - which is exactly what
# happened once during development.
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"
os.environ["API_KEY_PEPPER"] = "test-pepper"
os.environ["RATE_LIMIT_ENABLED"] = "false"

from app.database.session import Base, SessionLocal, engine  # noqa: E402
from app.models.entities import (  # noqa: E402
    AnswerKey,
    Area,
    AuditLog,
    Competency,
    Discipline,
    Exam,
    ExamBooklet,
    Question,
    QuestionAlias,
    QuestionAlternative,
    QuestionAsset,
    QuestionAttempt,
    QuestionDiscipline,
    QuestionOccurrence,
    QuestionReport,
    QuestionSkill,
    QuestionTopic,
    QuestionVersion,
    Skill,
    Source,
    SourceDocument,
    Topic,
)


@event.listens_for(engine, "connect")
def _skip_disk_syncs(connection, _record):
    """Nobody needs this database after a power cut, and waiting for the disk is most of the run."""
    connection.execute("PRAGMA synchronous=OFF")


@pytest.fixture(scope="session", autouse=True)
def _create_schema():
    # Second guard: never touch a database that is not the disposable one.
    url = str(engine.url)
    if TEST_DB.name not in url:
        raise RuntimeError(f"refusing to run destructive tests against {url!r}; expected {TEST_DB}")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.rollback()
        db.close()


@pytest.fixture
def clean_db(session):
    for model in (
        AuditLog,
        AnswerKey,
        QuestionAlias,
        QuestionAttempt,
        QuestionReport,
        QuestionSkill,
        QuestionTopic,
        QuestionDiscipline,
        QuestionVersion,
        QuestionAlternative,
        QuestionAsset,
        QuestionOccurrence,
        Question,
        Topic,
        Skill,
        Competency,
        Discipline,
        ExamBooklet,
        Exam,
        SourceDocument,
        Source,
        Area,
    ):
        session.query(model).delete()
    session.commit()
    return session


@pytest.fixture
def seeded(clean_db):
    """A minimal but realistic dataset.

    The content is synthetic FAKE TEST DATA and must never be imported into a
    real database; it exists only to exercise filtering, pagination and the
    answer-visibility rules.
    """
    db = clean_db
    source = Source(organization="INEP", slug="inep", is_official=True)
    db.add(source)
    db.flush()

    document = SourceDocument(
        source_id=source.id,
        url="https://example.invalid/FAKE_TEST_DATA.pdf",
        kind="prova",
        year=2024,
        sha256="0" * 64,
        page_count=10,
    )
    area_lang = Area(slug="linguagens", name="Linguagens, Códigos e suas Tecnologias")
    area_math = Area(slug="matematica", name="Matemática e suas Tecnologias")
    db.add_all([document, area_lang, area_math])
    db.flush()

    exam = Exam(year=2024, application="regular")
    db.add(exam)
    db.flush()
    booklet = ExamBooklet(exam_id=exam.id, day=1, booklet_number=1, color="azul", stable_key="TEST-2024-D1-AZUL")
    db.add(booklet)
    db.flush()

    created = []
    specs = [
        (1, "en", area_lang.id, "C", "FAKE TEST DATA english statement for testing"),
        (1, "es", area_lang.id, "D", "FAKE TEST DATA spanish statement for testing"),
        (2, "pt-BR", area_lang.id, "B", "FAKE TEST DATA portuguese statement about ecology"),
        (46, "pt-BR", area_math.id, "E", "FAKE TEST DATA mathematics statement about geometry"),
    ]
    for number, language, area_id, letter, statement in specs:
        question = Question(
            year=2024,
            application="regular",
            area_id=area_id,
            language=language,
            statement_plain_text=statement,
            content_hash=f"hash-{number}-{language}",
            status="published",
            data_quality_score=0.9,
        )
        db.add(question)
        db.flush()
        for position, alt_letter in enumerate("ABCDE"):
            db.add(
                QuestionAlternative(
                    question_id=question.id,
                    letter=alt_letter,
                    text_plain=f"FAKE alternative {alt_letter}",
                    position=position,
                )
            )
        db.add(
            QuestionOccurrence(
                question_id=question.id,
                booklet_id=booklet.id,
                source_document_id=document.id,
                number=number,
                page=number,
            )
        )
        db.add(
            AnswerKey(
                question_id=question.id,
                language=language,
                letter=letter,
                is_official=True,
                source_document_id=document.id,
                source_page=1,
            )
        )
        created.append(question)

    db.commit()
    return {"questions": created, "exam": exam, "booklet": booklet, "document": document}


@pytest.fixture
def client(seeded):
    from fastapi.testclient import TestClient

    from app.api.v1.deps import reset_rate_limits
    from app.main import app

    reset_rate_limits()
    return TestClient(app)
