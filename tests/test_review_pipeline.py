"""Answer-key conflicts, review reasons, catalogue maintenance and their API.

All data here is synthetic and lives in the disposable test database.
"""

from __future__ import annotations

import json
from pathlib import Path

import pymupdf
from sqlalchemy import select

from app.core.storage import LocalStorage
from app.models.entities import (
    AuditLog,
    Exam,
    ExamBooklet,
    Question,
    QuestionOccurrence,
    QuestionVersion,
    Source,
    SourceDocument,
)
from importer.coverage import _blocking_reason
from importer.extractors.question_extractor import ExtractedAlternative, ExtractedQuestion
from importer.integrity import run_integrity_checks
from importer.maintenance import prune_stale_booklets
from importer.parsers.answer_key import AnswerEntry, AnswerKeyDocument, AnswerKeyParser
from importer.pipeline import ImportPipeline, ImportStats

# -- helpers -------------------------------------------------------------------


def _extracted(number: int) -> ExtractedQuestion:
    return ExtractedQuestion(
        number=number,
        language="pt-BR",
        statement="Enunciado sintético suficientemente longo para validar.",
        alternatives=[ExtractedAlternative(letter=letter, text=letter.lower()) for letter in "ABCDE"],
        raw_text="",
        page_start=1,
        page_end=1,
        column=0,
        y_start=0.0,
        y_end=10.0,
    )


def _key(number: int, letter: str) -> AnswerKeyDocument:
    return AnswerKeyDocument(entries=[AnswerEntry(number=number, letter=letter, language="pt-BR", page=1)])


def _two_colours(db):
    """One logical question printed as number 1 (azul) and number 9 (amarelo)."""
    source = Source(organization="INEP", slug="inep-conflict-test", is_official=True)
    db.add(source)
    db.flush()
    gabaritos = []
    for colour in ("azul", "amarelo"):
        gabaritos.append(
            SourceDocument(
                source_id=source.id,
                url=f"https://example.invalid/gab_{colour}.pdf",
                kind="gabarito",
                year=2024,
                sha256="1" * 64,
            )
        )
    exam = Exam(year=2024, application="regular")
    db.add_all([*gabaritos, exam])
    db.flush()
    azul = ExamBooklet(exam_id=exam.id, day=1, stable_key="T-2024-D1-CD1-AZUL")
    amarelo = ExamBooklet(exam_id=exam.id, day=1, stable_key="T-2024-D1-CD2-AMARELO")
    db.add_all([azul, amarelo])
    db.flush()
    question = Question(year=2024, application="regular", content_hash="shared", language="pt-BR")
    db.add(question)
    db.flush()
    db.add_all(
        [
            QuestionOccurrence(question_id=question.id, booklet_id=azul.id, number=1),
            QuestionOccurrence(question_id=question.id, booklet_id=amarelo.id, number=9),
        ]
    )
    db.flush()
    pipeline = ImportPipeline(db, storage=LocalStorage(Path("data/assets"), "/assets"))
    return pipeline, question, (azul, gabaritos[0]), (amarelo, gabaritos[1])


def _link(pipeline, question, booklet_and_doc, number, key):
    booklet, document = booklet_and_doc
    stats = ImportStats(booklet=booklet.stable_key)
    result = pipeline._link_answer(
        question=question,
        booklet=booklet,
        extracted=_extracted(number),
        key_document=key,
        gabarito_doc=document if key is not None else None,
        stats=stats,
    )
    return result, stats


# -- answer-key conflicts ----------------------------------------------------------


def test_disagreeing_colours_are_a_conflict_whatever_the_import_order(clean_db):
    pipeline, question, azul, amarelo = _two_colours(clean_db)

    (letter, conflict), _ = _link(pipeline, question, azul, 1, _key(1, "B"))
    assert (letter, conflict) == ("B", False)

    (letter, conflict), stats = _link(pipeline, question, amarelo, 9, _key(9, "D"))
    assert conflict
    assert letter == "B"  # the stored letter is kept, never silently replaced
    assert any("answer conflict" in error for error in stats.errors)

    # Re-importing the first colour alone must not clear the conflict.
    (_, conflict), _ = _link(pipeline, question, azul, 1, _key(1, "B"))
    assert conflict

    # Once the keys agree the question is no longer blocked.
    (letter, conflict), _ = _link(pipeline, question, amarelo, 9, _key(9, "B"))
    assert (letter, conflict) == ("B", False)


def test_a_colour_without_a_key_entry_reuses_the_official_answer(clean_db):
    pipeline, question, azul, amarelo = _two_colours(clean_db)
    _link(pipeline, question, azul, 1, _key(1, "C"))

    (letter, conflict), _ = _link(pipeline, question, amarelo, 9, None)

    assert (letter, conflict) == ("C", False)


# -- catalogue maintenance -----------------------------------------------------


def _catalogue(tmp_path: Path, keys: list[str]) -> Path:
    payload = {
        "year": 2024,
        "applications": [
            {
                "slug": "regular",
                "booklets": [
                    {
                        "stable_key": key,
                        "day": 1,
                        "files": [{"kind": "prova", "url": f"https://download.inep.gov.br/{key}.pdf"}],
                    }
                    for key in keys
                ],
            }
        ],
    }
    (tmp_path / "2024.json").write_text(json.dumps(payload), encoding="utf-8")
    return tmp_path


def _stale_world(db):
    exam = Exam(year=2024, application="regular")
    other_year = Exam(year=2023, application="regular")
    db.add_all([exam, other_year])
    db.flush()
    current = ExamBooklet(exam_id=exam.id, day=1, stable_key="T-2024-D1-CD1-AZUL")
    stale = ExamBooklet(exam_id=exam.id, day=1, stable_key="T-2024-D1-CD1-AZUL-RESSO")
    uncatalogued_year = ExamBooklet(exam_id=other_year.id, day=1, stable_key="T-2023-D1-CD1-AZUL")
    db.add_all([current, stale, uncatalogued_year])
    db.flush()

    shared = Question(year=2024, application="regular", content_hash="shared", status="published")
    only_stale = Question(year=2024, application="regular", content_hash="only-stale", status="published")
    from_2023 = Question(year=2023, application="regular", content_hash="2023", status="published")
    db.add_all([shared, only_stale, from_2023])
    db.flush()
    db.add_all(
        [
            QuestionOccurrence(question_id=shared.id, booklet_id=current.id, number=1),
            QuestionOccurrence(question_id=shared.id, booklet_id=stale.id, number=1),
            QuestionOccurrence(question_id=only_stale.id, booklet_id=stale.id, number=2),
            QuestionOccurrence(question_id=from_2023.id, booklet_id=uncatalogued_year.id, number=1),
        ]
    )
    db.flush()
    return {"shared": shared, "only_stale": only_stale, "from_2023": from_2023, "stale": stale}


def test_prune_dry_run_reports_without_changing_anything(clean_db, tmp_path):
    world = _stale_world(clean_db)
    metadata = _catalogue(tmp_path, ["T-2024-D1-CD1-AZUL"])

    report = prune_stale_booklets(clean_db, apply=False, metadata_dir=metadata)

    assert [b["stable_key"] for b in report["stale_booklets"]] == ["T-2024-D1-CD1-AZUL-RESSO"]
    assert report["questions_deleted"] == 1
    assert report["published_deleted"] == 1
    assert report["occurrences_removed"] == 2
    assert clean_db.get(Question, world["only_stale"].id) is not None
    assert clean_db.query(QuestionOccurrence).count() == 4


def test_prune_removes_stale_booklets_and_only_their_orphans(clean_db, tmp_path):
    world = _stale_world(clean_db)
    metadata = _catalogue(tmp_path, ["T-2024-D1-CD1-AZUL"])
    try:
        prune_stale_booklets(clean_db, apply=True, metadata_dir=metadata)
        clean_db.flush()

        assert clean_db.get(Question, world["only_stale"].id) is None
        assert clean_db.get(Question, world["shared"].id) is not None
        # A year whose catalogue is missing is never treated as stale.
        assert clean_db.get(Question, world["from_2023"].id) is not None
        keys = set(clean_db.scalars(select(ExamBooklet.stable_key)))
        assert keys == {"T-2024-D1-CD1-AZUL", "T-2023-D1-CD1-AZUL"}
        log = clean_db.scalar(select(AuditLog).where(AuditLog.action == "booklet.prune"))
        assert log.old_value["stable_key"] == "T-2024-D1-CD1-AZUL-RESSO"
        assert log.new_value["booklet_deleted"] is True
    finally:
        clean_db.query(AuditLog).delete()
        clean_db.commit()


def test_prune_keeps_a_question_that_carries_review_history(clean_db, tmp_path):
    world = _stale_world(clean_db)
    clean_db.add(QuestionVersion(question_id=world["only_stale"].id, version=1, snapshot={}, changed_by="curator"))
    clean_db.flush()
    metadata = _catalogue(tmp_path, ["T-2024-D1-CD1-AZUL"])
    try:
        report = prune_stale_booklets(clean_db, apply=True, metadata_dir=metadata)
        clean_db.flush()

        assert report["questions_kept_because_of_history"] == [world["only_stale"].id]
        assert clean_db.get(Question, world["only_stale"].id) is not None
        # Its occurrence still needs the booklet, so the booklet stays too.
        assert clean_db.get(ExamBooklet, world["stale"].id) is not None
    finally:
        clean_db.query(QuestionVersion).delete()
        clean_db.query(AuditLog).delete()
        clean_db.commit()


# -- 2010 marked booklets ------------------------------------------------------


def _marked_booklet(ring_colour: tuple[float, float, float], doubled_ring_in: int | None = None) -> pymupdf.Document:
    """Questions 1-5 twice (English, then Spanish), then 6-35, one ring each."""
    doc = pymupdf.open()
    layout: list[tuple[str | None, int]] = [("Questões de 1 a 5 (opção inglês)", n) for n in range(1, 6)]
    layout += [("Questões de 1 a 5 (opção espanhol)", n) for n in range(1, 6)]
    layout += [(None, n) for n in range(6, 36)]
    page, y, heading_done = None, 0.0, set()
    for index, (heading, number) in enumerate(layout):
        if page is None or y > 700:
            page, y = doc.new_page(width=595, height=842), 60.0
        if heading and heading not in heading_done:
            page.insert_text((40, y), heading, fontsize=8)
            heading_done.add(heading)
            y += 16
        page.insert_text((40, y), f"QUESTÃO {number}", fontsize=9)
        letter_index = (number + (1 if heading and "espanhol" in heading else 0)) % 5
        for bullet in range(5):
            top = y + 10 + bullet * 14
            page.draw_rect(pymupdf.Rect(46, top, 53, top + 7), color=None, fill=(0.14, 0.12, 0.13))
            rings = 2 if index == doubled_ring_in else 1
            if bullet == letter_index:
                for _ in range(rings):
                    centre = pymupdf.Point(49.5, top + 3.5)
                    page.draw_oval(
                        pymupdf.Rect(centre.x - 7, centre.y - 6, centre.x + 7, centre.y + 6),
                        color=ring_colour,
                        fill=None,
                        width=1,
                    )
        y += 90
    return doc


def test_teal_ring_of_the_second_day_is_read_per_language():
    key = AnswerKeyParser()._parse_marked_booklet(_marked_booklet((0.0, 0.5, 0.5)))

    assert key is not None
    assert len(key.entries) == 40
    assert key.letter_for(1, "en") == "B"
    assert key.letter_for(1, "es") == "C"
    assert key.letter_for(6, "pt-BR") == "B"
    assert key.dual_language_numbers == {1, 2, 3, 4, 5}


def test_a_question_with_two_rings_is_left_unanswered_not_guessed():
    key = AnswerKeyParser()._parse_marked_booklet(_marked_booklet((0.0, 0.67, 0.0), doubled_ring_in=12))

    assert key is not None
    assert len(key.entries) == 39
    assert key.letter_for(8, "pt-BR") is None  # layout index 12 is question 8


# -- review reasons and provenance in the API -----------------------------------


def _admin_headers(session):
    from app.security.api_keys import issue_api_key

    issued = issue_api_key(session, name="review-reasons-test", pepper="test-pepper", scopes="admin", live=False)
    session.commit()
    return {"X-API-Key": issued.plaintext}


def test_public_provenance_says_when_text_was_recovered(client, seeded, clean_db):
    question = seeded["questions"][2]
    question.text_recovery = "glyph-names"
    clean_db.commit()

    body = client.get(f"/api/v1/questions/{question.id}").json()
    source = client.get(f"/api/v1/questions/{question.id}/source").json()

    assert body["data"]["source"]["text_recovery"] == "glyph-names"
    assert source["data"]["text_recovery"] == "glyph-names"


def test_review_queue_explains_why_a_question_is_held(client, seeded, clean_db):
    question = seeded["questions"][2]
    question.status = "needs_review"
    question.review_reasons = ["ANSWER_CONFLICT"]
    clean_db.commit()

    response = client.get("/api/v1/admin/reviews", headers=_admin_headers(clean_db))

    assert response.status_code == 200
    item = next(entry for entry in response.json()["data"] if entry["id"] == question.id)
    assert item["review_reasons"] == ["ANSWER_CONFLICT"]


# -- coverage and integrity ----------------------------------------------------------


def test_coverage_names_answer_conflicts():
    reason = _blocking_reason(
        "Enunciado suficientemente longo para validar.", None, 5, 1, False, review_reasons=["ANSWER_CONFLICT"]
    )
    assert reason == "answer_conflict"


def test_editions_before_2009_are_not_reported_without_area(seeded, clean_db):
    legacy = Question(year=2005, application="regular", content_hash="legacy", status="published")
    clean_db.add(legacy)
    clean_db.flush()

    report = run_integrity_checks(clean_db)

    assert legacy.id not in report["details"].get("questions_without_area", [])
    assert legacy.id not in report["details"].get("published_without_area", [])


def test_admin_gate_does_not_demand_an_area_before_2009(seeded, clean_db):
    from app.api.v1.admin import _question_flags

    question = seeded["questions"][2]
    question.area_id = None
    question.year = 2005
    assert "area_missing" not in _question_flags(clean_db, question)
    question.year = 2009
    assert "area_missing" in _question_flags(clean_db, question)


# -- renamed booklets are moved, not deleted ---------------------------------------

PROVA_2ND = "https://download.inep.gov.br/P2_01_AZUL_CH_CN_2016_REG.pdf"


def _second_application_catalogue(tmp_path: Path) -> Path:
    payload = {
        "year": 2016,
        "applications": [
            {
                "slug": "regular",
                "label": "Aplicação regular",
                "booklets": [
                    {
                        "stable_key": "ENEM-2016-REGULAR-D1-CD1-AZUL",
                        "day": 1,
                        "files": [{"kind": "prova", "url": "https://download.inep.gov.br/2016_PV_D1_CD1.pdf"}],
                    }
                ],
            },
            {
                "slug": "segunda_aplicacao",
                "label": "2ª aplicação",
                "booklets": [
                    {
                        "stable_key": "ENEM-2016-SEGUNDA_APLICACAO-D1-CD1-AZUL",
                        "day": 1,
                        "booklet_number": 1,
                        "color": "azul",
                        "files": [{"kind": "prova", "url": PROVA_2ND}],
                    }
                ],
            },
        ],
    }
    (tmp_path / "2016.json").write_text(json.dumps(payload), encoding="utf-8")
    return tmp_path


def _misfiled_second_application(db, *, shared_with_regular: bool = False):
    source = Source(organization="INEP", slug="inep-rekey-test", is_official=True)
    db.add(source)
    db.flush()
    prova = SourceDocument(source_id=source.id, url=PROVA_2ND, kind="prova", year=2016, sha256="2" * 64)
    exam = Exam(year=2016, application="regular")
    db.add_all([prova, exam])
    db.flush()
    regular = ExamBooklet(exam_id=exam.id, day=1, stable_key="ENEM-2016-REGULAR-D1-CD1-AZUL")
    misfiled = ExamBooklet(exam_id=exam.id, day=1, stable_key="ENEM-2016-REGULAR-D1-CD1-AZUL-_CN_2016_REG")
    db.add_all([regular, misfiled])
    db.flush()
    question = Question(year=2016, application="regular", content_hash="second", status="published")
    db.add(question)
    db.flush()
    db.add(QuestionOccurrence(question_id=question.id, booklet_id=misfiled.id, source_document_id=prova.id, number=1))
    if shared_with_regular:
        db.add(QuestionOccurrence(question_id=question.id, booklet_id=regular.id, number=7))
    db.flush()
    return question, misfiled


def test_rekey_moves_a_renamed_booklet_and_keeps_question_ids(clean_db, tmp_path):
    from importer.maintenance import rekey_renamed_booklets

    question, misfiled = _misfiled_second_application(clean_db)
    metadata = _second_application_catalogue(tmp_path)
    try:
        dry = rekey_renamed_booklets(clean_db, apply=False, metadata_dir=metadata)
        assert dry["renames"][0]["to"] == "ENEM-2016-SEGUNDA_APLICACAO-D1-CD1-AZUL"
        assert misfiled.stable_key.endswith("_CN_2016_REG")

        report = rekey_renamed_booklets(clean_db, apply=True, metadata_dir=metadata)
        clean_db.flush()

        assert report["applied"] and not report["problems"]
        assert misfiled.stable_key == "ENEM-2016-SEGUNDA_APLICACAO-D1-CD1-AZUL"
        assert clean_db.get(Exam, misfiled.exam_id).application == "segunda_aplicacao"
        assert clean_db.get(Question, question.id).application == "segunda_aplicacao"
        log = clean_db.scalar(select(AuditLog).where(AuditLog.action == "booklet.rekey"))
        assert log.new_value["questions_moved"] == [question.id]
    finally:
        clean_db.query(AuditLog).delete()
        clean_db.commit()


def test_rekey_refuses_to_split_a_question_printed_in_both_applications(clean_db, tmp_path):
    from importer.maintenance import rekey_renamed_booklets

    question, misfiled = _misfiled_second_application(clean_db, shared_with_regular=True)

    report = rekey_renamed_booklets(clean_db, apply=True, metadata_dir=_second_application_catalogue(tmp_path))

    assert not report["applied"]
    assert report["problems"][0]["question_ids"] == [question.id]
    assert misfiled.stable_key.endswith("_CN_2016_REG")
    assert question.application == "regular"


def test_prune_leaves_renamed_booklets_to_rekey(clean_db, tmp_path):
    question, _ = _misfiled_second_application(clean_db)

    report = prune_stale_booklets(clean_db, apply=False, metadata_dir=_second_application_catalogue(tmp_path))

    assert report["stale_booklets"] == []
    assert report["renamed_booklets_skipped"] == ["ENEM-2016-SEGUNDA_APLICACAO-D1-CD1-AZUL"]
    assert report["questions_deleted"] == 0
