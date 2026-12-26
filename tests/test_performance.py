"""Guards against query-count regressions.

These assert *shape*, not wall-clock time, so they stay stable on slow CI
machines while still catching the failure that matters: a serialisation change
that reintroduces a per-question query.
"""

from __future__ import annotations

import pytest
from sqlalchemy import event

from app.database.session import SessionLocal, engine
from app.services.questions import (
    QuestionFilters,
    build_query,
    load_full,
    serialize_questions,
)


@pytest.fixture
def query_counter():
    state = {"count": 0}

    def listener(conn, cursor, statement, parameters, context, executemany):
        state["count"] += 1

    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield state
    finally:
        event.remove(engine, "before_cursor_execute", listener)


def _serialize(session, limit: int) -> int:
    questions = load_full(session, build_query(QuestionFilters()).limit(limit))
    serialize_questions(session, questions)
    return len(questions)


def test_serialisation_query_count_does_not_grow_with_page_size(seeded, query_counter):
    """A page of N questions must not cost O(N) queries.

    Before batching, serialisation issued roughly five queries per question
    (256 for a page of 50). The lookups are now loaded once per page.
    """
    session = SessionLocal()
    try:
        _serialize(session, 1)  # warm up mappers and connection setup

        query_counter["count"] = 0
        _serialize(session, 1)
        one = query_counter["count"]

        query_counter["count"] = 0
        loaded = _serialize(session, 4)
        many = query_counter["count"]
    finally:
        session.close()

    assert loaded == 4
    assert many <= one, (
        f"query count grew with page size ({one} -> {many}); serialisation is issuing per-question queries again"
    )


def test_single_question_serialisation_builds_its_own_context(seeded):
    """Serialising one question without a shared context still works."""
    from app.services.questions import serialize_question

    session = SessionLocal()
    try:
        question = load_full(session, build_query(QuestionFilters()).limit(1))[0]
        payload = serialize_question(session, question)
    finally:
        session.close()

    assert payload.id == question.id
    assert payload.alternatives


def test_facets_read_the_questions_once(client, query_counter):
    """A text search reads every statement, so each query more is one reading more."""
    statements = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", listener)
    try:
        assert client.get("/api/v1/questions/facets?search=statement").status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert sum("statement_plain_text" in statement for statement in statements) == 1
