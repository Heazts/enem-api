"""How the application starts, answers failures and limits its callers."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError

from app.api.v1.deps import ApiError
from app.config import Settings, get_settings
from app.database.session import get_db
from app.main import app
from app.models.entities import ApiKey
from app.schemas.v1 import QuestionReviewDecisionRequest, SimulationRequest
from app.security import api_keys
from app.security.api_keys import issue_api_key
from app.security.web import MAX_BODY_BYTES, BodyLimit

ROOT = Path(__file__).resolve().parent.parent

# -- database creation ----------------------------------------------------


def _run(database: Path, *command: str) -> subprocess.CompletedProcess:
    """Run Python against its own database: the engine is built when the module loads."""
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{database.as_posix()}", "PYTHONPATH": str(ROOT)}
    # Not the repository root, to prove that the migrations are found from the source file.
    return subprocess.run([sys.executable, *command], cwd=database.parent, env=env, capture_output=True, text=True)


INIT = "from app.database.session import init_db; init_db()"


def test_an_empty_database_is_built_by_the_migrations(tmp_path):
    database = tmp_path / "new.db"
    script = f"import logging; logging.basicConfig(level='ERROR'); {INIT}; print(logging.getLogger().level)"

    created = _run(database, "-c", script)

    assert created.returncode == 0, created.stderr
    assert created.stdout.strip() == str(logging.ERROR)  # alembic.ini did not replace the logging
    # Fails when the database is not at the head as well as when the models differ from it.
    checked = _run(database, "-m", "alembic", "-c", str(ROOT / "alembic.ini"), "check")
    assert checked.returncode == 0, checked.stderr + checked.stdout


def test_a_database_behind_the_head_is_only_warned_about(tmp_path):
    database = tmp_path / "old.db"
    _run(database, "-m", "alembic", "-c", str(ROOT / "alembic.ini"), "upgrade", "3e5ac495a0bf")

    result = _run(database, "-c", INIT)

    assert result.returncode == 0, result.stderr
    assert "3e5ac495a0bf" in result.stderr and "alembic upgrade head" in result.stderr
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    assert not inspect(engine).has_table("question_aliases")
    engine.dispose()


def test_the_installed_command_does_not_reload(monkeypatch):
    import uvicorn

    from app.main import run

    options = {}
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: options.update(kwargs))
    run()
    assert not options.get("reload")


# -- request id and errors ------------------------------------------------


@pytest.mark.parametrize("sent", ["x" * 101, "a\tb"])
def test_an_unusable_request_id_is_replaced(client, sent):
    assert client.get("/health", headers={"X-Request-ID": "abc-1"}).headers["X-Request-ID"] == "abc-1"
    assert client.get("/health", headers={"X-Request-ID": sent}).headers["X-Request-ID"] != sent


def test_an_unexpected_error_is_logged_and_hidden(client, caplog):
    def broken():
        raise RuntimeError("secret detail")

    app.dependency_overrides[get_db] = broken
    try:
        response = client.get(
            "/api/v1/areas", headers={"X-Request-ID": "req-42", "Origin": get_settings().cors_origins[0]}
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "secret detail" not in response.text
    assert response.headers["X-Request-ID"] == "req-42"
    assert "Access-Control-Allow-Origin" in response.headers
    assert "req-42" in caplog.text and "secret detail" in caplog.text


def test_a_page_beyond_64_bits_is_refused(client):
    assert client.get("/api/v1/questions?page=99999999999999999999").status_code == 422
    assert client.get("/api/v1/questions?page=1000000000000000&limit=100").status_code == 200


@pytest.mark.parametrize("url", ["/api/v1/questions?search=a%00b", "/api/v1/questions/a%00b"])
def test_a_nul_character_is_refused(client, url):
    response = client.get(url)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


# -- probes and CORS ------------------------------------------------------


def test_ready_answers_503_without_a_database(client):
    class Down:
        def execute(self, *_):
            raise OperationalError("SELECT 1", {}, Exception("down"))

    app.dependency_overrides[get_db] = Down
    try:
        response = client.get("/ready")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "database": False, "questions_available": 0}


@pytest.mark.parametrize("path", ["/health", "/ready"])
def test_probes_answer_head(client, path):
    assert client.head(path).status_code == 200


def test_cors_allows_patch(client):
    response = client.options(
        "/api/v1/admin/reports/x",
        headers={"Origin": get_settings().cors_origins[0], "Access-Control-Request-Method": "PATCH"},
    )
    assert response.status_code == 200


# -- rate limit -----------------------------------------------------------


@pytest.fixture
def limited(client, monkeypatch):
    # A window this long cannot end in the middle of a test, short of the clock crossing its edge.
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    monkeypatch.setattr(get_settings(), "rate_limit_requests", 2)
    monkeypatch.setattr(get_settings(), "rate_limit_window_seconds", 10**9)
    return client


def _key(session, **fields) -> dict[str, str]:
    issued = issue_api_key(session, name="test", pepper=get_settings().api_key_pepper, **fields)
    session.commit()
    return {"X-API-Key": issued.plaintext}


def test_a_429_says_when_to_come_back(limited):
    assert [limited.get("/api/v1/areas").status_code for _ in range(3)] == [200, 200, 429]
    response = limited.get("/api/v1/areas")
    assert response.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    assert 0 < int(response.headers["Retry-After"]) <= 10**9


def test_callers_are_forgotten_when_the_window_ends(limited, monkeypatch):
    from app.api.v1 import deps

    clock = [5.0]
    monkeypatch.setattr(deps, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(get_settings(), "rate_limit_window_seconds", 10)
    for address in ("10.0.0.1", "10.0.0.2", "10.0.0.3"):
        assert TestClient(app, client=(address, 1)).get("/api/v1/areas").status_code == 200
    assert len(deps._counts) == 3

    clock[0] = 10.0
    assert limited.get("/api/v1/areas").status_code == 200
    assert len(deps._counts) == 1


def test_wrong_keys_run_out_even_before_a_right_one(limited, session):
    right = _key(session)
    wrong = {"X-API-Key": "enem_live_wrong"}
    assert limited.get("/api/v1/areas", headers=right).status_code == 200
    assert [limited.get("/api/v1/areas", headers=wrong).status_code for _ in range(3)] == [401, 401, 429]
    # Refused as well: a 200 here would tell a guesser which key is the right one.
    assert limited.get("/api/v1/areas", headers=right).status_code == 429
    # The address keeps its own quota for requests without a key.
    assert limited.get("/api/v1/areas").status_code == 200


def test_the_limit_is_on_unless_turned_off(monkeypatch):
    monkeypatch.delenv("RATE_LIMIT_ENABLED")
    assert Settings(_env_file=None).rate_limit_enabled


def test_a_whole_ipv6_network_shares_one_quota(limited):
    def ask(address: str) -> int:
        return TestClient(app, client=(address, 1)).get("/api/v1/areas").status_code

    assert [ask(f"2001:db8:0:1::{host}") for host in ("1", "2", "ffff:3")] == [200, 200, 429]
    assert ask("2001:db8:0:2::1") == 200
    # The same caller, seen by a server that listens on both versions.
    assert [ask(address) for address in ("192.0.2.1", "::ffff:192.0.2.1", "192.0.2.1")] == [200, 200, 429]
    assert ask("192.0.2.2") == 200


@pytest.mark.parametrize("body", [b"{", b"\xff", b" " * (MAX_BODY_BYTES + 1)])
def test_a_body_that_cannot_be_read_counts_too(limited, body):
    """FastAPI refuses it before the limiter runs."""
    codes = [
        limited.post("/api/v1/simulations", content=body, headers={"Content-Type": "application/json"}).status_code
        for _ in range(3)
    ]
    assert codes[0] == codes[1] in (400, 413, 422)
    assert codes[2] == 429


def test_a_request_is_counted_once(limited):
    invalid = {"questions": 0}
    codes = [limited.post("/api/v1/simulations", json=invalid).status_code for _ in range(3)]
    assert codes == [422, 422, 429]


# -- size of a body -------------------------------------------------------


@pytest.mark.parametrize("declared", [True, False])
def test_a_body_above_the_limit_is_refused(client, declared):
    body = b" " * (MAX_BODY_BYTES + 1)
    response = client.post(
        "/api/v1/simulations",
        content=body if declared else iter([body[:1000], body[1000:]]),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "BODY_TOO_LARGE"
    assert response.headers["X-Request-ID"]


def test_an_endless_body_is_dropped_at_the_limit():
    taken = 0

    async def endless():
        nonlocal taken
        taken += 1
        return {"type": "http.request", "body": b" " * 65536, "more_body": True}

    async def reads_it_all(scope, receive, send):
        while True:
            await receive()

    with pytest.raises(ApiError):
        asyncio.run(BodyLimit(reads_it_all)({}, endless, None))
    assert taken == MAX_BODY_BYTES // 65536 + 1


def test_the_largest_body_the_schemas_accept_fits():
    """Written the long way: every letter as \\uXXXX and every item on its own line."""
    review = {
        "decision": "publish",
        "note": "ã" * 2000,
        "statement": "ã" * 20000,
        "alternatives": [{"letter": letter, "text": "ã" * 10000} for letter in "ABCDE"],
    }
    simulation = {"exclude_ids": [str(uuid.uuid4()) for _ in range(5000)]}
    for schema, body in ((QuestionReviewDecisionRequest, review), (SimulationRequest, simulation)):
        schema.model_validate(body)
        assert len(json.dumps(body, indent=4)) < MAX_BODY_BYTES


# -- headers for browsers and caches --------------------------------------


@pytest.mark.parametrize(
    "path", ["/health", "/docs", "/explorer/", "/assets/none.png", "/api/v1/areas", "/api/v1/questions/none", "/%00"]
)
def test_every_answer_carries_the_security_headers(client, path):
    headers = client.get(path).headers
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]


def test_an_answer_given_to_a_key_is_never_cached(client, session):
    url = "/api/v1/questions?include_answer=true"
    assert client.get(url, headers=_key(session)).headers["Cache-Control"] == "no-store"
    assert "Cache-Control" not in client.get("/api/v1/questions").headers


# -- use of a key ---------------------------------------------------------


def test_the_use_of_a_key_is_written_once_per_interval(client, session, monkeypatch):
    headers = _key(session)
    uses = []
    started = time.monotonic()
    for step in (0, 1, api_keys.USE_INTERVAL_SECONDS + 1):
        with monkeypatch.context() as patch:
            patch.setattr(api_keys, "time", SimpleNamespace(monotonic=lambda at=started + step: at))
            assert client.get("/api/v1/areas", headers=headers).status_code == 200
        session.expire_all()
        uses.append(session.query(ApiKey).filter_by(prefix=headers["X-API-Key"][:18]).one().last_used_at)
        session.rollback()
    assert uses[0] is not None
    assert uses[0] == uses[1] < uses[2]


def test_a_key_works_while_an_import_holds_the_database(client, session):
    from app.database.session import engine

    headers = _key(session)
    with engine.connect() as importer:
        importer.exec_driver_sql("BEGIN IMMEDIATE")
        response = client.get("/api/v1/areas", headers=headers)
        importer.execute(text("ROLLBACK"))
    assert response.status_code == 200


# -- contract -------------------------------------------------------------


def test_the_contract_documents_the_errors_the_api_sends(client):
    schema = client.get("/openapi.json").json()
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    for path, operations in schema["paths"].items():
        if not path.startswith("/api/v1"):
            continue
        for operation in operations.values():
            for code in ("401", "404", "422", "429"):
                content = operation["responses"][code]["content"]["application/json"]
                assert content["schema"]["$ref"].endswith("/ErrorResponse"), (path, code)
