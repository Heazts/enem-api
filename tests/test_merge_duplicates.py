"""Joining the copies of a question, and what their old ids lead to afterwards.

The data here is synthetic. In the real case the copies came from the barcode and
the footer of the page, which name the colour of the booklet.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from sqlalchemy import select, text

from app.core.storage import LocalStorage
from app.models.entities import (
    AnswerKey,
    Area,
    AuditLog,
    Exam,
    ExamBooklet,
    Question,
    QuestionAlias,
    QuestionAlternative,
    QuestionAsset,
    QuestionAttempt,
    QuestionOccurrence,
    QuestionReport,
    QuestionVersion,
    Source,
    SourceDocument,
)
from importer.deduplication.merger import merge_edition
from importer.integrity import run_integrity_checks
from importer.maintenance import prune_unused_assets

STATEMENT = "Enunciado sintético, comprido o bastante para que duas questões diferentes não se confundam entre si."
MONDAY = datetime(2026, 12, 7, tzinfo=timezone.utc)


@pytest.fixture
def edition(clean_db):
    """An edition with four colours a day and a way to store one copy of a question."""
    db = clean_db
    # PostgreSQL always checks foreign keys; SQLite does when asked.
    db.execute(text("PRAGMA foreign_keys=ON"))
    source = Source(organization="INEP", slug="inep-merge-test", is_official=True)
    exam = Exam(year=2015, application="regular")
    areas = {slug: Area(slug=slug, name=slug) for slug in ("ciencias-natureza", "ciencias-humanas")}
    db.add_all([source, exam, *areas.values()])
    db.flush()
    document = SourceDocument(source_id=source.id, url="https://example.invalid/prova.pdf", kind="prova", year=2015)
    db.add(document)
    booklets = {}
    for day in (1, 2):
        for number, colour in enumerate(("azul", "amarelo", "branco", "rosa"), start=1):
            key = f"ENEM-2015-REGULAR-D{day}-CD{number}-{colour.upper()}"
            booklets[day, colour] = ExamBooklet(
                exam_id=exam.id, day=day, booklet_number=number, color=colour, stable_key=key
            )
    db.add_all(booklets.values())
    db.flush()
    stored = 0

    def store(
        places: dict[str, int],
        *,
        day: int = 1,
        letter: str | None = "B",
        area: str = "ciencias-natureza",
        statement: str = STATEMENT,
        texts: tuple[str | None, ...] = ("um.", "dois.", "três.", "quatro.", "cinco."),
        **columns,
    ) -> Question:
        nonlocal stored
        stored += 1
        question = Question(
            year=2015,
            application="regular",
            area_id=areas[area].id,
            statement_plain_text=statement,
            created_at=MONDAY + timedelta(hours=stored),
            **{"status": "published", "content_hash": "same", **columns},
        )
        db.add(question)
        db.flush()
        for position, (label, option) in enumerate(zip("ABCDE", texts, strict=True)):
            db.add(QuestionAlternative(question_id=question.id, letter=label, text_plain=option, position=position))
        for colour, number in places.items():
            db.add(
                QuestionOccurrence(
                    question_id=question.id,
                    booklet_id=booklets[day, colour].id,
                    source_document_id=document.id,
                    number=number,
                    page=3,
                    official_letter=letter,
                )
            )
        if letter is not None:
            db.add(AnswerKey(question_id=question.id, language="pt-BR", letter=letter, is_official=True))
        db.commit()
        return question

    yield db, exam, store
    db.rollback()
    db.execute(text("PRAGMA foreign_keys=OFF"))
    db.commit()


def _merge(db, exam, *, apply: bool = True) -> dict:
    report = merge_edition(db, exam, apply=apply)
    db.commit()
    db.expire_all()
    return report


def _aliases(db) -> dict[str, str]:
    return dict(db.execute(select(QuestionAlias.old_id, QuestionAlias.question_id)).all())


def test_copies_become_one_question_printed_in_every_booklet(edition):
    db, exam, store = edition
    blue = store({"azul": 7}).id
    yellow = store({"amarelo": 9}).id
    others = store({"branco": 11, "rosa": 13}).id
    alone = store({"azul": 8, "amarelo": 10}, content_hash="another").id

    assert _merge(db, exam, apply=False)["copies_joined"] == 2
    assert len(db.scalars(select(Question.id)).all()) == 4, "a dry run writes nothing"

    report = _merge(db, exam)

    assert (report["repeated_questions"], report["copies_joined"], report["left_alone"]) == (1, 2, [])
    assert set(db.scalars(select(Question.id))) == {blue, alone}
    assert _aliases(db) == {yellow: blue, others: blue}
    question = db.get(Question, blue)
    assert sorted(o.number for o in question.occurrences) == [7, 9, 11, 13]
    assert len(question.alternatives) == 5 and len(question.answer_keys) == 1
    assert len(db.scalars(select(QuestionAlternative.id)).all()) == 10, "the copies took their alternatives with them"
    records = {log.entity_id: log for log in db.scalars(select(AuditLog))}
    assert set(records) == {yellow, others}
    assert records[yellow].old_value["printed"] == ["ENEM-2015-REGULAR-D1-CD2-AMARELO Q9"]
    assert records[yellow].new_value["question_id"] == blue
    assert _merge(db, exam)["copies_joined"] == 0, "nothing is left to join"


def test_a_question_joined_twice_keeps_every_id_it_ever_had(edition):
    db, exam, store = edition
    first = store({"azul": 7}).id
    second = store({"amarelo": 9}).id
    _merge(db, exam)
    # A copy that turns out to be the better one: it stays, and the ids follow.
    reviewed = store({"branco": 11}, review_status="approved").id
    _merge(db, exam)

    assert _aliases(db) == {first: reviewed, second: reviewed}
    assert db.scalars(select(Question.id)).all() == [reviewed]


@pytest.mark.parametrize(
    ("worse", "better"),
    [
        ({"status": "needs_review"}, {}),
        ({"text_recovery": "glyph-names"}, {}),
        ({"review_status": None}, {"review_status": "rejected"}),
        ({"texts": ("um.", "dois.", "três.", "quatro.", None)}, {}),
    ],
)
def test_the_better_copy_stays_even_if_it_came_later(edition, worse, better):
    db, exam, store = edition
    store({"azul": 7}, **worse)
    expected = store({"amarelo": 9}, **better).id

    _merge(db, exam)

    assert db.scalars(select(Question.id)).all() == [expected]


def test_the_copy_with_the_larger_picture_stays(edition):
    db, exam, store = edition
    small, large = store({"azul": 7}), store({"amarelo": 9})
    for question, side in ((small, 100), (large, 200)):
        asset = QuestionAsset(
            question_id=question.id, hash=f"{side}", storage_key=f"q-{side}.png", width=side, height=side
        )
        db.add(asset)
        db.flush()
        # The picture is one of the alternatives, which has to go before it.
        question.alternatives[0].asset_id = asset.id
    db.commit()
    small_id, large_id = small.id, large.id

    _merge(db, exam)

    (asset,) = db.scalars(select(QuestionAsset))
    assert asset.question_id == large_id
    assert [a.letter for a in db.get(Question, large_id).alternatives if a.asset_id == asset.id] == ["A"]
    record = db.scalar(select(AuditLog).where(AuditLog.entity_id == small_id))
    assert record.old_value["assets"] == ["q-100.png"]


def test_history_moves_with_the_copy(edition):
    db, exam, store = edition
    kept, copy = store({"azul": 7}, review_status="approved"), store({"amarelo": 9})
    for question, versions in ((kept, 2), (copy, 1)):
        for version in range(1, versions + 1):
            db.add(QuestionVersion(question_id=question.id, version=version, snapshot={"of": question.id}))
    db.add(QuestionReport(question_id=copy.id, category="image", description="Figura trocada"))
    # One participant answered both copies: only the latest answer counts.
    for question, participant, answer, day in (
        (kept, "ana", "A", 0),
        (copy, "ana", "B", 1),
        (copy, "bia", "C", 0),
    ):
        db.add(
            QuestionAttempt(
                question_id=question.id,
                participant_hash=participant,
                selected_answer=answer,
                is_correct=answer == "B",
                updated_at=MONDAY + timedelta(days=day),
            )
        )
    db.commit()
    kept_id, copy_id = kept.id, copy.id

    _merge(db, exam)

    versions = db.execute(select(QuestionVersion.version, QuestionVersion.snapshot).order_by(QuestionVersion.version))
    assert [(version, snapshot["of"]) for version, snapshot in versions] == [(1, kept_id), (2, kept_id), (3, copy_id)]
    attempts = db.execute(select(QuestionAttempt.participant_hash, QuestionAttempt.selected_answer)).all()
    assert dict(attempts) == {"ana": "B", "bia": "C"}
    for model in (QuestionVersion, QuestionAttempt, QuestionReport):
        assert set(db.scalars(select(model.question_id))) == {kept_id}
    record = db.scalar(select(AuditLog).where(AuditLog.entity_id == copy_id))
    assert record.old_value["history"] == {"question_versions": 1, "question_reports": 1, "question_attempts": 2}


def test_the_answer_of_the_copy_is_kept_when_the_question_has_none(edition):
    db, exam, store = edition
    kept = store({"azul": 7}, letter=None, review_status="approved").id
    store({"amarelo": 9}, letter="D")

    _merge(db, exam)

    assert db.execute(select(AnswerKey.question_id, AnswerKey.letter)).all() == [(kept, "D")]


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        ({"places": {"azul": 7}}, {"places": {"azul": 9}}, "two numbers of the same booklet"),
        ({}, {"day": 2}, "different days"),
        ({}, {"area": "ciencias-humanas"}, "different areas"),
        ({}, {"letter": "C"}, "answer keys differ"),
        ({"letter": None, "cancelled": True}, {}, "cancelled in some booklets only"),
        ({"review_status": "approved"}, {"review_status": "rejected"}, "review decided differently"),
        ({"statement": "Qual é?"}, {"statement": "Qual é?"}, "too little text"),
    ],
)
def test_copies_that_may_not_be_one_question_are_left_alone(edition, first, second, reason):
    db, exam, store = edition
    ids = [store(**{"places": {"azul": 7}, **first}).id, store(**{"places": {"amarelo": 9}, **second}).id]

    report = _merge(db, exam)

    assert report["copies_joined"] == 0
    (left,) = report["left_alone"]
    assert reason in left["reason"] and left["question_ids"] == ids
    assert set(db.scalars(select(Question.id))) == set(ids) and _aliases(db) == {}


def test_integrity_check_reports_copies_and_aliases_that_lead_nowhere(edition):
    db, exam, store = edition
    live = store({"azul": 7}).id
    store({"amarelo": 9})
    assert run_integrity_checks(db)["details"]["identical_questions"] == [
        {"year": 2015, "application": "regular", "copies": 2}
    ]

    _merge(db, exam)
    checks = run_integrity_checks(db)["failures"]
    assert not {"identical_questions", "aliases_without_question", "aliases_of_live_questions"} & set(checks)

    db.execute(text("PRAGMA foreign_keys=OFF"))
    db.add_all([QuestionAlias(old_id=live, question_id=live), QuestionAlias(old_id="old", question_id="gone")])
    db.flush()
    checks = run_integrity_checks(db)["failures"]
    assert (checks["aliases_without_question"], checks["aliases_of_live_questions"]) == (1, 1)


def test_deleting_a_question_takes_its_old_ids_along(edition):
    db, exam, store = edition
    kept = store({"azul": 7}).id
    store({"amarelo": 9})
    _merge(db, exam)

    db.delete(db.get(Question, kept))
    db.commit()

    assert _aliases(db) == {}


# -- the API ---------------------------------------------------------------


@pytest.fixture
def joined(client, seeded, clean_db):
    """The seeded question 2, after a copy of it in the yellow booklet was joined: ``(client, old id, id)``."""
    db, question = clean_db, seeded["questions"][2]
    booklet = ExamBooklet(
        exam_id=seeded["exam"].id, day=1, booklet_number=2, color="amarelo", stable_key="TEST-2024-D1-AMARELO"
    )
    copy = Question(
        year=question.year,
        application=question.application,
        area_id=question.area_id,
        statement_plain_text=question.statement_plain_text,
        content_hash=question.content_hash,
        status="published",
        text_recovery="glyph-names",
    )
    db.add_all([booklet, copy])
    db.flush()
    for letter in "ABCDE":
        db.add(QuestionAlternative(question_id=copy.id, letter=letter, text_plain=f"FAKE alternative {letter}"))
    db.add(QuestionOccurrence(question_id=copy.id, booklet_id=booklet.id, number=5, page=4, official_letter="B"))
    db.commit()
    old_id = copy.id
    assert _merge(db, seeded["exam"])["copies_joined"] == 1
    return client, old_id, question.id


def test_an_old_id_still_reaches_the_question(joined):
    client, old_id, question_id = joined

    data = client.get(f"/api/v1/questions/{old_id}").json()["data"]

    assert data["id"] == question_id
    assert [(o["booklet_color"], o["number"]) for o in data["occurrences"]] == [("azul", 2), ("amarelo", 5)]
    assert data["number"] == 2, "the number of the first booklet"
    source = client.get(f"/api/v1/questions/{old_id}/source").json()
    assert source["meta"]["chain"][0]["id"] == question_id
    assert source["data"] == client.get(f"/api/v1/questions/{question_id}/source").json()["data"]
    assert client.get("/api/v1/questions/unknown").status_code == 404


def test_answers_and_reports_sent_under_an_old_id_count_for_the_question(joined, clean_db):
    client, old_id, question_id = joined
    participant = str(UUID(int=7))

    for asked, answer in ((old_id, "A"), (question_id, "B")):
        body = {"participant_id": participant, "selected_answer": answer}
        response = client.post(f"/api/v1/questions/{asked}/responses", json=body)
        assert response.status_code == 200
        assert response.json()["data"]["question_id"] == question_id
        assert response.json()["data"]["respondents"] == 1, "the same person, the same question"
    body = {"category": "image", "description": "A figura não aparece na questão."}
    assert client.post(f"/api/v1/questions/{old_id}/reports", json=body).status_code == 200

    assert set(clean_db.scalars(select(QuestionReport.question_id))) == {question_id}


def test_simulations_accept_old_ids(joined):
    client, old_id, question_id = joined

    body = {"questions": 10, "languages": ["pt-BR"], "exclude_ids": [old_id]}
    drawn = client.post("/api/v1/simulations", json=body).json()["data"]["questions"]
    assert drawn and question_id not in {question["id"] for question in drawn}

    answers = [{"question_id": old_id, "selected_answer": "B"}, {"question_id": question_id, "selected_answer": "A"}]
    graded = client.post("/api/v1/simulations/grade?include_answer=true", json={"answers": answers}).json()["data"]
    assert [(item["question_id"], item["is_correct"]) for item in graded] == [(old_id, True), (question_id, False)]


# -- files left behind -------------------------------------------------------


def test_only_files_no_question_uses_are_pruned(edition, tmp_path):
    db, _, store = edition
    storage = LocalStorage(tmp_path)
    used = storage.put("questions/2015/cd1/q007-aaaa.png", b"used")
    storage.put("questions/2015/cd2/q009-aaaa.png", b"unused")
    storage.put("readme.txt", b"not an image of the importer")
    with pytest.raises(ValueError, match="no question of this database has an image"):
        prune_unused_assets(db, tmp_path, apply=True)
    db.add(QuestionAsset(question_id=store({"azul": 7}).id, storage_key=used.key))
    db.commit()

    assert prune_unused_assets(db, tmp_path)["unused_by_year"] == {"2015": 1}
    assert storage.exists("questions/2015/cd2/q009-aaaa.png"), "a dry run deletes nothing"

    assert prune_unused_assets(db, tmp_path, apply=True)["unused_files"] == 1
    left = sorted(path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*") if path.is_file())
    assert left == ["questions/2015/cd1/q007-aaaa.png", "readme.txt"]
    assert not (tmp_path / "questions/2015/cd2").exists()
