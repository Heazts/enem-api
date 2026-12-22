"""The number, the source and the order a question is shown with, and what lists promise."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import event

from app.models.entities import AnswerKey, Exam, ExamBooklet, QuestionAttempt, QuestionOccurrence, SourceDocument

BLUE = "TEST-2024-D1-AZUL"
YELLOW = "TEST-2024-D1-AMARELO"


@pytest.fixture
def yellow(seeded, clean_db):
    """The questions of the blue booklet, printed in another order in a yellow one."""
    document = SourceDocument(
        source_id=seeded["document"].source_id,
        url="https://example.invalid/FAKE_YELLOW.pdf",
        kind="prova",
        year=2024,
        sha256="1" * 64,
    )
    booklet = ExamBooklet(
        exam_id=seeded["exam"].id, day=1, booklet_number=2, color="amarelo", stable_key=YELLOW, label="CD2"
    )
    clean_db.add_all([document, booklet])
    clean_db.flush()
    english, spanish, ecology, geometry = seeded["questions"]
    for question, number in ((english, 3), (spanish, 3), (ecology, 60), (geometry, 2)):
        clean_db.add(
            QuestionOccurrence(
                question_id=question.id,
                booklet_id=booklet.id,
                source_document_id=document.id,
                number=number,
                page=number,
            )
        )
    clean_db.commit()
    return booklet


def shown(response):
    assert response.status_code == 200, response.text
    return [(item["number"], item["language"]) for item in response.json()["data"]]


def test_a_booklet_shows_its_own_numbers_and_pdf_in_its_own_order(client, yellow):
    for response in (
        client.get(f"/api/v1/booklets/{YELLOW}/questions"),
        client.get("/api/v1/questions", params={"booklet": YELLOW}),
    ):
        assert shown(response) == [(2, "pt-BR"), (3, "en"), (3, "es"), (60, "pt-BR")]
        assert {item["source"]["document_sha256"] for item in response.json()["data"]} == {"1" * 64}


def test_pages_of_a_booklet_follow_each_other(client, yellow):
    pages = [
        client.get(f"/api/v1/booklets/{YELLOW}/questions", params={"limit": 3, "page": page}).json()
        for page in (1, 2, 3)
    ]
    assert [[item["number"] for item in page["data"]] for page in pages] == [[2, 3, 3], [60], []]
    assert [page["pagination"]["total"] for page in pages] == [4, 4, 4]


def test_the_number_asked_for_is_the_number_shown(client, yellow):
    response = client.get("/api/v1/questions", params={"question_number": 60})
    assert shown(response) == [(60, "pt-BR")]
    assert response.json()["data"][0]["source"]["document_sha256"] == "1" * 64

    random = client.get("/api/v1/questions/random", params={"booklet": YELLOW, "question_number": 60})
    assert shown(random) == [(60, "pt-BR")]


def test_the_day_asked_for_gives_the_number(client, seeded, clean_db):
    second_day = ExamBooklet(exam_id=seeded["exam"].id, day=2, booklet_number=5, stable_key="TEST-2024-D2")
    clean_db.add(second_day)
    clean_db.flush()
    clean_db.add(QuestionOccurrence(question_id=seeded["questions"][3].id, booklet_id=second_day.id, number=136))
    clean_db.commit()

    assert shown(client.get("/api/v1/questions", params={"day": 2})) == [(136, "pt-BR")]


def test_without_a_place_the_first_booklet_gives_the_number(client, seeded, yellow):
    question = seeded["questions"][2]
    body = client.get(f"/api/v1/questions/{question.id}").json()["data"]
    assert body["number"] == 2
    assert body["source"]["document_sha256"] == "0" * 64
    assert [place["number"] for place in body["occurrences"]] == [2, 60]


def test_an_exam_is_listed_by_day_and_number(client, seeded, yellow, clean_db):
    first_day = seeded["questions"][3]
    second_day = seeded["questions"][2]
    booklet = ExamBooklet(exam_id=seeded["exam"].id, day=2, booklet_number=5, stable_key="TEST-2024-D2")
    clean_db.add(booklet)
    clean_db.flush()
    clean_db.query(QuestionOccurrence).filter_by(question_id=second_day.id).delete()
    clean_db.add(QuestionOccurrence(question_id=second_day.id, booklet_id=booklet.id, number=1))
    clean_db.commit()

    response = client.get(f"/api/v1/exams/{seeded['exam'].id}/questions")
    assert shown(response) == [(1, "en"), (1, "es"), (46, "pt-BR"), (1, "pt-BR")]
    assert [item["id"] for item in response.json()["data"]][2:] == [first_day.id, second_day.id]


def test_a_longer_page_of_a_booklet_costs_no_more_queries(client, yellow):
    from app.database.session import engine

    statements = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    def cost(limit):
        statements.clear()
        assert len(shown(client.get(f"/api/v1/booklets/{YELLOW}/questions", params={"limit": limit}))) == limit
        return len(statements)

    event.listen(engine, "before_cursor_execute", listener)
    try:
        assert cost(4) <= cost(1)
    finally:
        event.remove(engine, "before_cursor_execute", listener)


def test_flags_nobody_checked_are_not_published(client):
    question = client.get("/api/v1/questions").json()["data"][0]
    assert "has_table" not in question and "has_equation" not in question

    spec = client.get("/openapi.json").json()
    names = {parameter["name"] for parameter in spec["paths"]["/api/v1/questions"]["get"]["parameters"]}
    assert not names & {"has_table", "has_equation"}
    assert (
        "Disponível em"
        in spec["components"]["schemas"]["QuestionPublic"]["properties"]["has_source_text"]["description"]
    )


def _answer(session, question, letter, times):
    session.add_all(
        [
            QuestionAttempt(
                question_id=question.id,
                participant_hash=uuid.uuid4().hex,
                selected_answer=letter,
                is_correct=True,
            )
            for _ in range(times)
        ]
    )
    session.commit()


def test_right_answers_follow_the_key_of_today(client, seeded, clean_db):
    question = seeded["questions"][2]
    _answer(clean_db, question, "B", 20)
    url = f"/api/v1/questions/{question.id}"
    assert client.get(url).json()["data"]["response_stats"]["correct_percentage"] == 100

    clean_db.query(AnswerKey).filter_by(question_id=question.id).one().letter = "D"
    clean_db.commit()

    stats = client.get(url).json()["data"]["response_stats"]
    assert (stats["respondents"], stats["correct_responses"], stats["correct_percentage"]) == (20, 0, 0)
    assert stats["observed_difficulty"] == "very_hard"
    totals = {
        level: client.get("/api/v1/questions", params={"difficulty": level}).json()["pagination"]["total"]
        for level in ("very_easy", "very_hard")
    }
    assert totals == {"very_easy": 0, "very_hard": 1}


def test_no_share_of_right_answers_without_a_right_answer(client, seeded, clean_db):
    question = seeded["questions"][2]
    _answer(clean_db, question, "B", 20)
    question.cancelled = True
    clean_db.commit()

    stats = client.get(f"/api/v1/questions/{question.id}").json()["data"]["response_stats"]
    assert stats["respondents"] == 20
    assert stats["correct_percentage"] is None and stats["observed_difficulty"] is None


def test_grading_a_response_needs_a_key_when_answers_do(client, seeded, clean_db, monkeypatch):
    from app.config import get_settings
    from app.security.api_keys import issue_api_key

    url = f"/api/v1/questions/{seeded['questions'][2].id}"
    payload = {"selected_answer": "B", "participant_id": str(uuid.uuid4())}
    assert client.post(f"{url}/responses", json=payload).status_code == 200

    monkeypatch.setattr(get_settings(), "api_key_enabled", True)
    refused = client.post(f"{url}/responses", json=payload)
    assert refused.status_code == 401
    assert refused.json() == client.get(url, params={"include_answer": "true"}).json()

    key = issue_api_key(clean_db, name="reader", pepper="test-pepper", scopes="read", live=False)
    clean_db.commit()
    assert client.post(f"{url}/responses", json=payload, headers={"X-API-Key": key.plaintext}).status_code == 200


@pytest.mark.parametrize("path", ["/api/v1/exams?year=", "/api/v1/questions?year=", "/api/v1/questions/random?seed="])
def test_numbers_too_large_for_the_database_are_refused(client, path):
    assert client.get(path + "9" * 20).status_code == 422


def test_exams_of_a_year_have_a_fixed_order(client, clean_db):
    clean_db.add_all([Exam(year=2024, application=name) for name in ("segunda_aplicacao", "ppl", "digital")])
    clean_db.commit()
    pages = [client.get("/api/v1/exams", params={"limit": 1, "page": page}).json()["data"] for page in (1, 2, 3, 4)]
    assert [page[0]["application"] for page in pages] == ["digital", "ppl", "regular", "segunda_aplicacao"]


def test_booklets_of_a_day_are_listed_by_number(client, seeded, clean_db):
    for number in (4, 3):
        clean_db.add(
            ExamBooklet(exam_id=seeded["exam"].id, day=1, booklet_number=number, stable_key=f"TEST-2024-CD{number}")
        )
    clean_db.commit()
    booklets = client.get(f"/api/v1/exams/{seeded['exam'].id}/booklets").json()["data"]
    assert [booklet["booklet_number"] for booklet in booklets] == [1, 3, 4]


def test_date_times_say_they_are_utc(client):
    question = client.get("/api/v1/questions").json()["data"][0]
    assert question["created_at"].endswith("Z") and question["updated_at"].endswith("Z")
    assert client.get("/api/v1/dataset").json()["data"]["last_updated_at"].endswith("Z")


def test_question_lists_of_the_catalogue_are_described_and_keep_the_answer(client, seeded):
    paths = client.get("/openapi.json").json()["paths"]
    for path in (
        "/exams/{exam_id}",
        "/areas/{slug}",
        "/disciplines/{slug}",
        "/topics/{slug}",
        "/booklets/{stable_key}",
    ):
        schema = paths[f"/api/v1{path}/questions"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        assert "$ref" in schema, path

    url = f"/api/v1/booklets/{BLUE}/questions"
    assert "correct_answer" not in client.get(url).json()["data"][0]
    assert client.get(url, params={"include_answer": "true"}).json()["data"][0]["correct_answer"] == "C"
