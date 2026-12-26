"""API behaviour tests: filtering, pagination, answer visibility, provenance."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
import uuid

import pytest


def admin_headers(session, scopes="admin"):
    from app.security.api_keys import issue_api_key

    issued = issue_api_key(
        session,
        name="review-test",
        pepper="test-pepper",
        scopes=scopes,
        live=False,
    )
    session.commit()
    return {"X-API-Key": issued.plaintext}


def test_health_and_ready(client):
    assert client.get("/health").json()["status"] == "ok"
    ready = client.get("/ready").json()
    assert ready["database"] is True
    assert ready["questions_available"] == 4


def test_list_questions_returns_envelope_and_pagination(client):
    body = client.get("/api/v1/questions", params={"limit": 2}).json()
    assert body["pagination"]["total"] == 4
    assert body["pagination"]["total_pages"] == 2
    assert body["pagination"]["has_next"] is True
    assert body["pagination"]["has_previous"] is False
    assert len(body["data"]) == 2


def test_answer_never_leaks_in_public_payload(client):
    """The correct answer must be absent from every field, not just hidden."""
    raw = json.dumps(client.get("/api/v1/questions").json())
    assert "correct_answer" not in raw
    assert "answer_is_official" not in raw

    single = client.get("/api/v1/questions").json()["data"][0]
    detail = json.dumps(client.get(f"/api/v1/questions/{single['id']}").json())
    assert "correct_answer" not in detail


def test_include_answer_returns_official_letter(client, seeded):
    question = seeded["questions"][2]
    body = client.get(f"/api/v1/questions/{question.id}", params={"include_answer": "true"}).json()["data"]
    assert body["correct_answer"] == "B"
    assert body["answer_is_official"] is True


def test_foreign_language_block_keeps_separate_answers(client, seeded):
    """Question 1 exists twice with different official answers per language."""
    english, spanish = seeded["questions"][0], seeded["questions"][1]

    en_body = client.get(f"/api/v1/questions/{english.id}", params={"include_answer": "true"}).json()["data"]
    es_body = client.get(f"/api/v1/questions/{spanish.id}", params={"include_answer": "true"}).json()["data"]

    assert en_body["number"] == es_body["number"] == 1
    assert en_body["language"] == "en"
    assert es_body["language"] == "es"
    assert en_body["correct_answer"] == "C"
    assert es_body["correct_answer"] == "D"


def test_answer_requires_official_key_for_requested_language(client, seeded, clean_db):
    from app.models.entities import AnswerKey

    question = seeded["questions"][0]
    wrong_language = client.get(
        f"/api/v1/questions/{question.id}",
        params={"include_answer": "true", "language": "es"},
    ).json()["data"]
    assert wrong_language["correct_answer"] is None

    key = clean_db.query(AnswerKey).filter_by(question_id=question.id).one()
    key.is_official = False
    clean_db.commit()
    unverified = client.get(f"/api/v1/questions/{question.id}", params={"include_answer": "true"}).json()["data"]
    assert unverified["correct_answer"] is None


def test_filters(client):
    assert client.get("/api/v1/questions", params={"area": "matematica"}).json()["pagination"]["total"] == 1
    assert client.get("/api/v1/questions", params={"language": "es"}).json()["pagination"]["total"] == 1
    assert client.get("/api/v1/questions", params={"year": 2024}).json()["pagination"]["total"] == 4
    assert client.get("/api/v1/questions", params={"year": 1999}).json()["pagination"]["total"] == 0
    assert client.get("/api/v1/questions", params={"question_number": 46}).json()["pagination"]["total"] == 1


def test_search_takes_percent_and_underscore_literally(client):
    """Somebody who looks for "50%" does not want every text with a 50 in it."""
    for name in ("search", "topic"):
        for wildcards in ("%%", "__"):
            response = client.get("/api/v1/questions", params={name: wildcards})
            assert response.status_code == 200
            assert response.json()["pagination"]["total"] == 0, (name, wildcards)


def test_search_matches_statement(client):
    body = client.get("/api/v1/search", params={"q": "geometry"}).json()
    assert body["pagination"]["total"] == 1
    assert "mathematics" in body["data"][0]["statement"].lower()


def test_count_and_facets(client):
    assert client.get("/api/v1/questions/count").json()["data"]["count"] == 4
    facets = client.get("/api/v1/questions/facets").json()["data"]
    assert {f["key"] for f in facets["years"]} == {"2024"}
    assert {f["key"] for f in facets["languages"]} == {"en", "es", "pt-BR"}


def test_random_is_reproducible_with_seed(client):
    first = client.get("/api/v1/questions/random", params={"limit": 3, "seed": 42}).json()
    second = client.get("/api/v1/questions/random", params={"limit": 3, "seed": 42}).json()
    assert [q["id"] for q in first["data"]] == [q["id"] for q in second["data"]]


def test_random_respects_filters(client):
    body = client.get("/api/v1/questions/random", params={"limit": 5, "area": "matematica"}).json()
    assert all(q["area"]["slug"] == "matematica" for q in body["data"])


def test_source_endpoint_exposes_full_provenance(client, seeded):
    question = seeded["questions"][0]
    body = client.get(f"/api/v1/questions/{question.id}/source").json()
    assert body["data"]["document_sha256"] == "0" * 64
    assert body["data"]["is_official"] is True
    levels = [entry["level"] for entry in body["meta"]["chain"]]
    assert levels == ["question", "occurrence", "booklet", "document", "organization"]


def test_unknown_question_returns_structured_error(client):
    response = client.get("/api/v1/questions/does-not-exist")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "QUESTION_NOT_FOUND"


def test_validation_error_is_structured(client):
    response = client.get("/api/v1/questions", params={"limit": 9999})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"

    malformed_years = client.get("/api/v1/questions", params={"years": "2024,not-a-year"})
    assert malformed_years.status_code == 422

    invalid_difficulty = client.get("/api/v1/questions", params={"difficulty": "impossible"})
    assert invalid_difficulty.status_code == 422


def test_stats_are_computed_from_the_database(client):
    data = client.get("/api/v1/stats").json()["data"]
    assert data["total_questions"] == 4
    assert data["questions_by_language"] == {"en": 1, "es": 1, "pt-BR": 2}
    assert data["years_available"] == [2024]


def test_simulation_returns_requested_questions_without_single_area_oversampling(client, monkeypatch):
    from app.api.v1 import insights

    original_random_questions = insights.random_questions
    requested_limits = []

    def track_limit(session, filters, limit, *, seed=None):
        requested_limits.append(limit)
        return original_random_questions(session, filters, limit, seed=seed)

    monkeypatch.setattr(insights, "random_questions", track_limit)
    body = client.post("/api/v1/simulations", json={"questions": 3, "seed": 1}).json()

    assert body["data"]["returned"] == 3
    assert requested_limits == [3]
    assert "correct_answer" not in json.dumps(body)


def test_simulation_grade_batches_answer_lookup_and_respects_language(client, seeded):
    english, spanish = seeded["questions"][:2]
    response = client.post(
        "/api/v1/simulations/grade?include_answer=true",
        json={
            "answers": [
                {"question_id": english.id, "selected_answer": "C"},
                {"question_id": spanish.id, "selected_answer": "A"},
            ]
        },
    )

    assert response.status_code == 200
    results = response.json()["data"]
    assert [item["question_id"] for item in results] == [english.id, spanish.id]
    assert results[0]["correct_answer"] == "C"
    assert results[0]["is_correct"] is True
    assert results[1]["correct_answer"] == "D"
    assert results[1]["is_correct"] is False


def test_simulation_grade_requires_explicit_answer_access(client, seeded):
    response = client.post(
        "/api/v1/simulations/grade",
        json={"answers": [{"question_id": seeded["questions"][0].id}]},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "ANSWER_ACCESS_REQUIRED"


def test_export_only_includes_questions_from_redistributable_documents(client, seeded, session):
    from app.models.entities import SourceDocument

    response = client.get("/api/v1/export/questions", params={"format": "json"}).json()
    assert response["data"] == []

    document = session.get(SourceDocument, seeded["document"].id)
    document.redistributable = True
    session.commit()

    response = client.get("/api/v1/export/questions", params={"format": "json"}).json()
    assert len(response["data"]) == 4
    assert response["meta"] == {"api_version": "v1"}


@pytest.fixture
def exportable(client, seeded, session, monkeypatch):
    """The four questions may be exported, two at a time."""
    from app.api.v1 import insights
    from app.models.entities import SourceDocument

    session.get(SourceDocument, seeded["document"].id).redistributable = True
    session.commit()
    monkeypatch.setattr(insights, "EXPORT_BATCH", 2)
    return client


def test_export_in_batches_misses_and_repeats_nothing(exportable, seeded):
    expected = {question.id for question in seeded["questions"]}

    def export(**params) -> str:
        return exportable.get("/api/v1/export/questions", params=params).text

    ids = {
        "json": [row["id"] for row in json.loads(export(format="json"))["data"]],
        "jsonl": [json.loads(line)["id"] for line in export(format="jsonl").splitlines()],
        "csv": [row["id"] for row in csv.DictReader(io.StringIO(export(format="csv")))],
    }
    assert ids["json"] == ids["jsonl"] == ids["csv"]
    assert len(ids["json"]) == 4 and set(ids["json"]) == expected
    assert len(export(format="jsonl", limit=3).splitlines()) == 3


def test_export_costs_as_many_requests_as_its_pages(exportable, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    monkeypatch.setattr(get_settings(), "rate_limit_requests", 3)
    monkeypatch.setattr(get_settings(), "rate_limit_window_seconds", 10**9)
    # Two pages each: the second one takes the last request and one more.
    codes = [exportable.get("/api/v1/export/questions").status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_a_slow_reader_of_an_export_does_not_keep_a_connection(exportable, seeded):
    from app.api.v1.insights import _export_rows
    from app.database.session import SessionLocal, engine

    idle = engine.pool.checkedout()
    with SessionLocal() as db:
        rows = _export_rows(db, [question.id for question in seeded["questions"]], False)
        next(rows)
        assert engine.pool.checkedout() == idle


def test_question_error_report_can_be_submitted(client, seeded):
    question = seeded["questions"][0]
    response = client.post(
        f"/api/v1/questions/{question.id}/reports",
        json={"category": "statement", "description": "O enunciado parece incompleto."},
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["question_id"] == question.id
    assert body["category"] == "statement"
    assert body["status"] == "open"


def test_admin_review_queue_requires_admin_scope(client, seeded, clean_db):
    question = seeded["questions"][0]
    question.status = "needs_review"
    clean_db.commit()

    assert client.get("/api/v1/admin/reviews").status_code == 401
    reader_headers = admin_headers(clean_db, scopes="read")
    assert client.get("/api/v1/admin/reviews", headers=reader_headers).status_code == 403

    headers = admin_headers(clean_db)
    response = client.get("/api/v1/admin/reviews", headers=headers)

    assert response.status_code == 200
    assert response.json()["pagination"]["total"] == 1
    item = response.json()["data"][0]
    assert item["id"] == question.id
    assert item["official_answer"] == "C"
    assert item["source_sha256"] == "0" * 64


def test_admin_cannot_publish_until_review_blockers_are_fixed(client, seeded, clean_db):
    from sqlalchemy import select

    from app.models.entities import Question

    question = seeded["questions"][0]
    question.status = "needs_review"
    question.area_id = None
    clean_db.commit()
    headers = admin_headers(clean_db)

    blocked = client.post(
        f"/api/v1/admin/reviews/{question.id}",
        headers=headers,
        json={"decision": "publish", "note": "PDF conferido"},
    )

    assert blocked.status_code == 409
    assert "area_missing" in blocked.json()["error"]["details"]["flags"]
    assert clean_db.scalar(select(Question).where(Question.id == question.id)).status == "needs_review"

    approved = client.post(
        f"/api/v1/admin/reviews/{question.id}",
        headers=headers,
        json={
            "decision": "publish",
            "note": "PDF conferido e área confirmada",
            "area_slug": "linguagens",
        },
    )

    assert approved.status_code == 200
    assert approved.json()["data"]["status"] == "published"
    assert approved.json()["data"]["flags"] == []


def test_admin_review_creates_immutable_version_and_audit_log(client, seeded, clean_db):
    from sqlalchemy import select

    from app.models.entities import AuditLog, QuestionVersion

    question = seeded["questions"][0]
    question.status = "needs_review"
    clean_db.commit()
    headers = admin_headers(clean_db)

    response = client.post(
        f"/api/v1/admin/reviews/{question.id}",
        headers=headers,
        json={"decision": "reopen", "note": "Conferir a página do PDF novamente"},
    )

    assert response.status_code == 200
    version = clean_db.scalar(select(QuestionVersion).where(QuestionVersion.question_id == question.id))
    log = clean_db.scalar(
        select(AuditLog).where(
            AuditLog.entity_type == "question",
            AuditLog.entity_id == question.id,
        )
    )
    assert version.snapshot["status"] == "needs_review"
    assert version.changed_by == "review-test"
    assert log.action == "question.review.reopen"


def test_admin_moderates_reports_with_resolution_note(client, seeded, clean_db):
    question = seeded["questions"][0]
    report_id = client.post(
        f"/api/v1/questions/{question.id}/reports",
        json={"category": "statement", "description": "Conferir a transcrição"},
    ).json()["data"]["id"]
    headers = admin_headers(clean_db)

    response = client.patch(
        f"/api/v1/admin/reports/{report_id}",
        headers=headers,
        json={"status": "resolved"},
    )
    assert response.status_code == 422

    response = client.patch(
        f"/api/v1/admin/reports/{report_id}",
        headers=headers,
        json={"status": "resolved", "resolution_note": "Conferido no PDF original"},
    )
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "resolved"


def test_platform_responses_are_anonymous_and_deduplicated(client, seeded):
    question = seeded["questions"][2]
    participant_id = str(uuid.uuid4())
    url = f"/api/v1/questions/{question.id}/responses"

    first = client.post(
        url,
        json={"selected_answer": "B", "participant_id": participant_id},
    ).json()["data"]
    assert first["is_correct"] is True
    assert first["respondents"] == 1
    assert first["correct_responses"] == 1
    assert first["source"] == "platform"

    updated = client.post(
        url,
        json={"selected_answer": "A", "participant_id": participant_id},
    ).json()["data"]
    assert updated["is_correct"] is False
    assert updated["respondents"] == 1
    assert updated["correct_responses"] == 0


def test_observed_difficulty_requires_a_minimum_sample():
    from app.services.questions import _observed_difficulty

    assert _observed_difficulty(50, 19) is None
    assert _observed_difficulty(50, 20) == "medium"
    assert _observed_difficulty(20, 20) == "very_hard"


def test_difficulty_filter_uses_observed_platform_results(client, seeded, clean_db):
    from app.models.entities import QuestionAttempt

    question = seeded["questions"][3]
    clean_db.add_all(
        [
            QuestionAttempt(
                question_id=question.id,
                participant_hash=f"{index:064x}",
                selected_answer="E",
                is_correct=True,
            )
            for index in range(20)
        ]
    )
    clean_db.commit()

    response = client.get("/api/v1/questions", params={"difficulty": "very_easy"}).json()
    assert [item["id"] for item in response["data"]] == [question.id]
    assert response["data"][0]["response_stats"]["observed_difficulty"] == "very_easy"


def test_skill_and_content_filters(client, seeded, clean_db):
    from app.models.entities import (
        Competency,
        QuestionSkill,
        QuestionTopic,
        Skill,
        Topic,
    )

    question = seeded["questions"][3]
    topic = Topic(slug="razao-proporcao", name="Razão e proporção")
    competency = Competency(code="C6", description="Competência de teste")
    clean_db.add_all([topic, competency])
    clean_db.flush()
    skill = Skill(
        code="H1",
        description="Habilidade de teste",
        area_id=question.area_id,
        competency_id=competency.id,
    )
    clean_db.add(skill)
    clean_db.flush()
    clean_db.add_all(
        [
            QuestionTopic(
                question_id=question.id,
                topic_id=topic.id,
                classification_method="official",
                verified=True,
            ),
            QuestionSkill(
                question_id=question.id,
                skill_id=skill.id,
                classification_method="official",
                is_official=True,
                verified=True,
            ),
        ]
    )
    clean_db.commit()

    by_topic = client.get("/api/v1/questions", params={"topic": "razão e proporção"}).json()
    by_text_topic = client.get("/api/v1/questions", params={"topic": "geometry"}).json()
    by_skill = client.get("/api/v1/questions", params={"skill": "H1C6"}).json()
    assert [item["id"] for item in by_topic["data"]] == [question.id]
    assert [item["id"] for item in by_text_topic["data"]] == [question.id]
    assert [item["id"] for item in by_skill["data"]] == [question.id]
    assert by_skill["data"][0]["skills"][0]["competency_code"] == "C6"


def test_simulation_applies_all_requested_languages_and_exclusions(client, seeded):
    excluded = seeded["questions"][0]
    response = client.post(
        "/api/v1/simulations",
        json={
            "questions": 1,
            "languages": ["en", "es"],
            "exclude_ids": [excluded.id],
            "seed": 7,
        },
    ).json()["data"]

    assert response["returned"] == 1
    assert response["questions"][0]["language"] == "es"


def test_simulation_respects_discipline_filter(client, seeded, clean_db):
    from app.models.entities import Discipline, QuestionDiscipline

    question = seeded["questions"][3]
    discipline = Discipline(
        area_id=question.area_id,
        slug="matematica-aplicada",
        name="Matemática aplicada",
    )
    clean_db.add(discipline)
    clean_db.flush()
    clean_db.add(
        QuestionDiscipline(
            question_id=question.id,
            discipline_id=discipline.id,
            classification_method="manual",
            verified=True,
        )
    )
    clean_db.commit()

    response = client.post(
        "/api/v1/simulations",
        json={"questions": 1, "disciplines": [discipline.slug]},
    ).json()["data"]

    assert [item["id"] for item in response["questions"]] == [question.id]


def test_explorer_is_served_from_the_api_itself(client):
    """The browser console shares the API origin, so no CORS entry is needed."""
    response = client.get("/explorer/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    # Keep the API path relative to the configured same-origin base URL.
    assert 'const V1 = "/api/v1";' in response.text
    assert "location.origin" in response.text


def test_explorer_runs_only_the_scripts_written_in_it(client):
    """Text from a question must never become code, even if the page forgets to escape it."""
    response = client.get("/explorer/")
    policy = dict(part.split(" ", 1) for part in response.headers["Content-Security-Policy"].split("; "))
    scripts = re.findall(r"<script>(.*?)</script>", response.text.replace("\r\n", "\n"), re.DOTALL)
    digests = [base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() for script in scripts]

    assert len(scripts) == 2
    assert policy["script-src"] == " ".join(f"'sha256-{digest}'" for digest in digests)
    assert policy["default-src"] == "'none'"
    # A cached page keeps its policy when the server answers that it has not changed.
    cached = client.get("/explorer/", headers={"If-None-Match": response.headers["ETag"]})
    assert cached.status_code == 304
    assert cached.headers["Content-Security-Policy"] == response.headers["Content-Security-Policy"]


def test_the_page_policy_follows_the_file(tmp_path):
    from app.security.web import _page_policy

    page = tmp_path / "index.html"
    policies = []
    for step, content in enumerate(
        (b"<script>\na()\n</script>", b"<script>\r\na()\r\n</script>", b"<script>b()</script>")
    ):
        page.write_bytes(content)
        policies.append(_page_policy(page, step))
    # A browser reads both line endings as the same script.
    assert policies[0] == policies[1] != policies[2]
    page.write_bytes(b"<p>no script</p>")
    assert "script-src 'none'" in _page_policy(page, 3)


def test_explorer_filters_are_parameters_the_api_knows(client):
    """The page sends each field under its own name, and the API ignores a name it does not know."""
    page = client.get("/explorer/").text
    filters = page[page.index('id="view-questoes"') : page.index('id="view-simulado"')]
    names = set(re.findall(r'\bname="(\w+)"', filters))
    parameters = client.get("/openapi.json").json()["paths"]["/api/v1/questions"]["get"]["parameters"]

    assert {"search", "area", "year", "booklet"} <= names
    assert names <= {parameter["name"] for parameter in parameters}


def test_cancelled_question_never_returns_a_correct_answer(client, seeded, clean_db):
    """INEP annulled it, so no letter is correct - whatever the key printed."""
    from app.models.entities import Question

    question = clean_db.get(Question, seeded["questions"][2].id)
    question.cancelled = True
    clean_db.commit()

    body = client.get(f"/api/v1/questions/{question.id}", params={"include_answer": "true"}).json()["data"]

    assert body["cancelled"] is True
    assert body["correct_answer"] is None


def test_facets_label_an_application_named_only_by_its_exam(client, seeded, clean_db):
    from app.models.entities import Exam

    question = seeded["questions"][2]
    question.application = "belem_ananindeua_e_marituba"
    clean_db.add(
        Exam(
            year=2024,
            application="belem_ananindeua_e_marituba",
            application_label="Aplicação BELÉM, ANANINDEUA E MARITUBA",
        )
    )
    clean_db.commit()

    facets = client.get("/api/v1/questions/facets").json()["data"]

    labels = {f["key"]: f["label"] for f in facets["applications"]}
    assert labels["belem_ananindeua_e_marituba"] == "Aplicação BELÉM, ANANINDEUA E MARITUBA"
    assert labels["regular"] == "Aplicação regular"
