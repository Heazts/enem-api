"""How the application starts, answers failures and limits its callers."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError

from app.config import get_settings
from app.database.session import get_db
from app.main import app
from app.models.entities import ApiKey
from app.security import api_keys
from app.security.api_keys import issue_api_key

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
