"""Searches ignore case and accents, and take everything else literally."""

from __future__ import annotations

import unicodedata

import pytest

from app.models.entities import QuestionAlternative, QuestionTopic, Topic


@pytest.fixture
def texts(seeded, clean_db):
    africa, water, currency, price = seeded["questions"]
    africa.statement_plain_text = "FAKE A ÁFRICA e a colonização"
    water.statement_plain_text = "FAKE O ciclo da água"
    clean_db.query(QuestionAlternative).filter_by(question_id=currency.id, letter="A").one().text_plain = "CÂMBIO"
    price.statement_plain_text = "FAKE f(x) = [a+b]. 50% de C:\\temp"
    clean_db.commit()
    return seeded["questions"]


def found(client, **params):
    response = client.get("/api/v1/questions", params=params)
    assert response.status_code == 200
    return [item["id"] for item in response.json()["data"]]


@pytest.mark.parametrize("name", ["search", "topic"])
@pytest.mark.parametrize(
    ("position", "terms"),
    [
        (0, ["África", "africa", "ÁFRICA", "COLONIZACAO", unicodedata.normalize("NFD", "áfrica")]),
        (1, ["agua", "água", "ÁGUA", "água"]),
        (2, ["cambio", "Câmbio"]),
    ],
)
def test_case_and_accents_do_not_matter(client, texts, name, position, terms):
    for term in terms:
        assert found(client, **{name: term}) == [texts[position].id], term


def test_the_search_endpoint_ignores_them_too(client, texts):
    body = client.get("/api/v1/search", params={"q": "africa"}).json()
    assert [item["id"] for item in body["data"]] == [texts[0].id]


def test_a_topic_is_found_by_its_name_without_accents(client, texts, clean_db):
    topic = Topic(slug="razao-proporcao", name="Razão e proporção")
    clean_db.add(topic)
    clean_db.flush()
    clean_db.add(QuestionTopic(question_id=texts[3].id, topic_id=topic.id, classification_method="official"))
    clean_db.commit()
    for term in ("RAZAO E PROPORCAO", "Razão-Proporção"):
        assert found(client, topic=term) == [texts[3].id], term


def test_signs_are_literal(client, texts):
    for term in ("50%", "f(x)", "[a+b]", "C:\\temp"):
        assert found(client, search=term) == [texts[3].id], term
    for term in ("a.ua", "f.x", "[ab]", "^FAKE", "a|b", "\\d"):
        assert found(client, search=term) == [], term


def test_search_has_a_contract_and_refuses_impossible_years(client):
    schema = client.get("/openapi.json").json()["paths"]["/api/v1/search"]["get"]["responses"]["200"]
    assert "$ref" in schema["content"]["application/json"]["schema"]
    assert client.get("/api/v1/search", params={"q": "agua", "year": 10**30}).status_code == 422
    assert client.get("/api/v1/export/questions", params={"year": 10**30}).status_code == 422
    assert client.post("/api/v1/simulations", json={"seed": 2**64}).status_code == 422


def test_a_report_with_a_nul_character_is_refused(client, seeded):
    url = f"/api/v1/questions/{seeded['questions'][0].id}/reports"
    body = {"category": "other", "description": "texto com \x00 no meio"}
    assert client.post(url, json=body).status_code == 422
