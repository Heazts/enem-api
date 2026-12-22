from __future__ import annotations

import logging
from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

logger = logging.getLogger(__name__)

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


class Base(DeclarativeBase):
    pass


def _engine_kwargs(database_url: str) -> dict:
    if database_url.startswith("sqlite"):
        return {"connect_args": {"check_same_thread": False}}
    return {"pool_pre_ping": True}


settings = get_settings()
engine = create_engine(settings.database_url, future=True, **_engine_kwargs(settings.database_url))
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Build an empty database through the migrations; leave any other one as it is.

    Upgrading a database that holds data is the operator's decision, so one at
    another revision only gets a warning.
    """
    from alembic import command
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    with engine.connect() as connection:
        empty = not set(inspect(connection).get_table_names()) - {"alembic_version"}
        current = MigrationContext.configure(connection).get_current_heads()

    if not ALEMBIC_INI.is_file():
        if empty:
            raise RuntimeError(
                f"cannot create the database: {ALEMBIC_INI} not found; run from a copy of the repository"
            )
        return

    config = Config(ALEMBIC_INI, attributes={"configure_logging": False})
    if empty:
        command.upgrade(config, "head")
        return

    expected = ScriptDirectory.from_config(config).get_heads()
    if set(current) != set(expected):
        logger.warning(
            "the database is at revision %s and this version expects %s: run `alembic upgrade head`",
            ", ".join(current) or "(none)",
            ", ".join(expected),
        )
