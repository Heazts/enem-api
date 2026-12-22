"""The gate a reviewer's decision goes through, and the cost of the review queue."""

from __future__ import annotations

import pytest
from sqlalchemy import event, select

from app.database.session import engine
from app.models.entities import AnswerKey, AuditLog, Question, QuestionAlternative, QuestionOccurrence, SourceDocument

UNDECODABLE = "\x03\x04\x05\x06 FAKE \x03\x04\x05"


@pytest.fixture
def headers(seeded, clean_db):
    from app.security.api_keys import issue_api_key

    issued = issue_api_key(clean_db, name="ana", pepper="test-pepper", scopes="admin", live=False)
    clean_db.commit()
    return {"X-API-Key": issued.plaintext}


@pytest.fixture
def held(seeded, clean_db):
    """A question waiting for review whose data has nothing wrong with it."""
    question = seeded["questions"][0]
    question.status = "needs_review"
    clean_db.commit()
    return question


@pytest.fixture
def new_key(seeded, clean_db):
    """The official document a corrected letter is read from."""
    document = SourceDocument(
        source_id=seeded["document"].source_id,
        url="https://example.invalid/FAKE_KEY.pdf",
        kind="gabarito",
        year=2024,
        sha256="1" * 64,
    )
    clean_db.add(document)
    clean_db.commit()
    return document


def _decide(client, headers, question, decision="publish", **body):
    return client.post(
        f"/api/v1/admin/reviews/{question.id}",
        headers=headers,
        json={"decision": decision, "note": "PDF conferido", **body},
    )


def _flags(response):
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "QUESTION_REVIEW_BLOCKED"
    return response.json()["error"]["details"]["flags"]


def _keys_disagree(seeded, clean_db, question):
    occurrence = clean_db.scalar(select(QuestionOccurrence).where(QuestionOccurrence.question_id == question.id))
    occurrence.official_letter = "D"  # the stored key says C
    clean_db.commit()


def _held_for_conflict(seeded, clean_db, question):
    question.review_reasons = ["ANSWER_CONFLICT"]
    clean_db.commit()


@pytest.mark.parametrize("conflict", [_keys_disagree, _held_for_conflict])
def test_disagreeing_keys_block_until_the_letter_is_stated_with_its_source(
    client, seeded, clean_db, headers, held, new_key, conflict
):
    conflict(seeded, clean_db, held)

    assert _flags(_decide(client, headers, held)) == ["answer_conflict"]
    # The letter alone says nothing about which key is right.
    assert _flags(_decide(client, headers, held, answer_letter="C")) == ["answer_conflict"]

    settled = _decide(
        client, headers, held, answer_letter="C", answer_source_document_id=new_key.id, answer_source_page=2
    )
    assert settled.status_code == 200
    assert settled.json()["data"]["status"] == "published"
    assert settled.json()["data"]["flags"] == []


@pytest.mark.parametrize(
    ("text", "flag"), [(UNDECODABLE, "alternative_undecodable"), ("  ", "alternative_content_missing")]
)
def test_unreadable_or_empty_alternatives_block(client, clean_db, headers, held, text, flag):
    alternative = clean_db.scalar(
        select(QuestionAlternative).where(QuestionAlternative.question_id == held.id, QuestionAlternative.letter == "B")
    )
    alternative.text_plain = text
    clean_db.commit()

    assert _flags(_decide(client, headers, held)) == [flag]

    corrected = [{"letter": letter, "text": f"FAKE corrected {letter}"} for letter in "ABCDE"]
    assert _decide(client, headers, held, alternatives=corrected).status_code == 200


def test_publishing_records_the_reviewer_and_clears_the_reasons(client, clean_db, headers, held):
    held.review_reasons = ["AMBIGUOUS_PARSE"]
    clean_db.commit()

    assert _decide(client, headers, held).status_code == 200

    clean_db.expire_all()
    question = clean_db.get(Question, held.id)
    log = clean_db.scalar(select(AuditLog).where(AuditLog.entity_id == held.id))
    assert question.review_reasons is None
    assert question.reviewed_by == log.actor == "ana"
    assert question.reviewed_at is not None
    # What the question was held for is still on record.
    assert log.old_value["review_reasons"] == ["AMBIGUOUS_PARSE"]


def test_reopening_keeps_the_reasons(client, clean_db, headers, held):
    held.review_reasons = ["AMBIGUOUS_PARSE"]
    clean_db.commit()

    assert _decide(client, headers, held, decision="reopen").status_code == 200

    clean_db.expire_all()
    question = clean_db.get(Question, held.id)
    assert (question.review_reasons, question.reviewed_by) == (["AMBIGUOUS_PARSE"], None)


@pytest.mark.parametrize("decision", ["publish", "reopen"])
def test_a_changed_letter_needs_its_official_source(client, clean_db, headers, held, new_key, decision):
    def stored():
        clean_db.expire_all()
        key = clean_db.scalar(select(AnswerKey).where(AnswerKey.question_id == held.id))
        return key.letter, key.source_document_id, key.source_page

    before = stored()
    refused = _decide(client, headers, held, decision, answer_letter="E")
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "ANSWER_SOURCE_REQUIRED"
    assert stored() == before

    # Confirming the letter already recorded changes nothing, so needs no source.
    assert _decide(client, headers, held, decision, answer_letter="C").status_code == 200

    accepted = _decide(
        client, headers, held, decision, answer_letter="E", answer_source_document_id=new_key.id, answer_source_page=2
    )
    assert accepted.status_code == 200
    assert stored() == ("E", new_key.id, 2)


def test_queue_query_count_does_not_grow_with_page_size(client, headers):
    count = 0

    def listener(conn, cursor, statement, parameters, context, executemany):
        nonlocal count
        count += 1

    def cost(limit):
        nonlocal count
        count = 0
        response = client.get("/api/v1/admin/reviews", headers=headers, params={"status": "all", "limit": limit})
        assert len(response.json()["data"]) == limit
        return count

    event.listen(engine, "before_cursor_execute", listener)
    try:
        cost(1)  # warm up
        assert cost(4) <= cost(1)
    finally:
        event.remove(engine, "before_cursor_execute", listener)
