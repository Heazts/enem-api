"""How a simulation is drawn, what it accepts and how it is graded."""

from __future__ import annotations

import random
from collections import Counter

import pytest
from sqlalchemy import event

from app.database.session import engine
from app.models.entities import Area, Question
from app.schemas.v1 import SimulationRequest
from app.services.questions import QuestionFilters, random_questions

URL = "/api/v1/simulations"


@pytest.fixture
def executed():
    statements = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", listener)


@pytest.fixture
def four_areas(clean_db):
    """Areas with 30, 30, 30 and 3 published questions. FAKE TEST DATA."""
    sizes = {"area-a": 30, "area-b": 30, "area-c": 30, "area-d": 3}
    for slug, size in sizes.items():
        area = Area(slug=slug, name=slug)
        clean_db.add(area)
        clean_db.flush()
        for number in range(size):
            clean_db.add(
                Question(
                    year=2024,
                    application="regular",
                    area_id=area.id,
                    language="pt-BR",
                    statement_plain_text=f"FAKE TEST DATA {slug} {number}",
                    content_hash=f"{slug}-{number}",
                    status="published",
                )
            )
    clean_db.commit()
    return list(sizes)


@pytest.fixture
def client(clean_db):
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def _draw(client, **body):
    response = client.post(URL, json=body)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["returned"] == len(data["questions"]) == len({q["id"] for q in data["questions"]})
    return data


def _by_area(data):
    return Counter(question["area"]["slug"] for question in data["questions"])


def test_the_count_is_shared_between_the_areas_and_the_remainder_spread(client, four_areas):
    counts = _by_area(_draw(client, questions=11, areas=four_areas[:3], seed=1))

    assert sorted(counts.values()) == [3, 4, 4]


def test_an_area_that_runs_short_gives_its_places_to_the_others(client, four_areas):
    counts = _by_area(_draw(client, questions=40, areas=four_areas, seed=1))

    assert counts["area-d"] == 3
    assert sorted(counts[slug] for slug in four_areas[:3]) == [12, 12, 13]


def test_a_simulation_returns_all_there_is_when_asked_for_more(client, four_areas):
    data = _draw(client, questions=180, areas=four_areas, seed=1)

    assert (data["requested"], data["returned"]) == (180, 93)


def test_a_seed_repeats_the_simulation(client, four_areas):
    def ids(seed):
        return [q["id"] for q in _draw(client, questions=20, areas=four_areas, seed=seed)["questions"]]

    assert ids(7) == ids(7)
    assert ids(7) != ids(8)


def test_a_seed_does_not_depend_on_the_order_the_database_answers_in(four_areas, session):
    chosen = random_questions(session, QuestionFilters(), 10, seed=7)

    ids = sorted(session.query(Question.id).all())
    assert [q.id for q in chosen] == [row.id for row in random.Random(7).sample(ids, k=10)]


def test_ids_are_drawn_in_a_fixed_order(client, four_areas, executed):
    """SQLite happens to repeat itself without ORDER BY; PostgreSQL does not promise to."""
    _draw(client, questions=5, seed=1)
    _draw(client, questions=5, areas=four_areas, seed=1)

    draws = [sql for sql in executed if "FROM questions" in sql and "statement_plain_text" not in sql]
    assert len(draws) == 2
    assert all("ORDER BY questions.id" in sql for sql in draws)


def test_the_number_of_queries_does_not_depend_on_the_length_of_the_lists(client, four_areas, executed):
    _draw(client, questions=8, areas=four_areas[:1], exclude_ids=["x"], seed=1)
    one = len(executed)
    executed.clear()

    _draw(
        client,
        questions=8,
        areas=four_areas + [f"unknown-{n}" for n in range(20)],
        disciplines=[],
        languages=["pt-BR", "en", "es"],
        years=list(range(2000, 2026)),
        exclude_ids=[f"id-{n}" for n in range(5000)],
        seed=1,
    )
    assert len(executed) == one


@pytest.mark.parametrize(
    ("field", "values"),
    [
        ("areas", [f"area-{n}" for n in range(100)]),
        ("disciplines", [f"discipline-{n}" for n in range(100)]),
        ("languages", [f"l{n}" for n in range(100)]),
        ("years", list(range(1998, 2098))),
        ("exclude_ids", [f"id-{n}" for n in range(5001)]),
        ("exclude_ids", ["x" * 1000]),
        ("years", [10**30]),
    ],
)
def test_lists_and_their_items_have_a_maximum(client, field, values):
    response = client.post(URL, json={"questions": 1, field: values})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_repeated_values_count_once(client, four_areas):
    request = SimulationRequest(areas=["b", "a", "b"], years=[2024, 2024], exclude_ids=["x", "x"])
    assert (request.areas, request.years, request.exclude_ids) == (["b", "a"], [2024], ["x"])

    counts = _by_area(_draw(client, questions=10, areas=["area-a", "area-a", "area-b"], seed=1))
    assert counts == {"area-a": 5, "area-b": 5}


def test_a_simulation_of_the_largest_size_can_be_graded(client, clean_db):
    clean_db.add_all(
        Question(id=f"q-{n}", year=2024, application="regular", language="pt-BR", content_hash=f"h-{n}")
        for n in range(180)
    )
    clean_db.commit()

    def grade(size):
        answers = [{"question_id": f"q-{n}", "selected_answer": "A"} for n in range(size)]
        return client.post(f"{URL}/grade?include_answer=true", json={"answers": answers})

    assert len(grade(180).json()["data"]) == 180
    assert grade(181).status_code == 422


def test_include_answer_in_the_query_is_enough_to_get_the_answers(client, seeded):
    with_answers = client.post(f"{URL}?include_answer=true", json={"questions": 4}).json()["data"]["questions"]
    without = client.post(URL, json={"questions": 4}).json()["data"]["questions"]

    assert sorted(q["correct_answer"] for q in with_answers) == ["B", "C", "D", "E"]
    assert all("correct_answer" not in q for q in without)
    assert "include_answers" not in SimulationRequest.model_fields
