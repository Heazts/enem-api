"""Create a consistent SQLite backup using SQLite's online backup API."""

from __future__ import annotations

import argparse
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.engine import make_url

from app.config import get_settings


def backup_sqlite(source_path: Path, destination: Path) -> Path:
    source_path = source_path.resolve()
    destination = destination.resolve()
    if source_path == destination:
        raise ValueError("backup destination must differ from the database file")
    if not source_path.is_file():
        raise FileNotFoundError(f"database file does not exist: {source_path}")
    if destination.exists():
        raise FileExistsError(f"backup already exists: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    if temporary.exists():
        raise FileExistsError(f"temporary backup already exists: {temporary}")

    try:
        source_uri = f"file:{source_path.as_posix()}?mode=ro"
        with closing(sqlite3.connect(source_uri, uri=True)) as source:
            with closing(sqlite3.connect(temporary)) as target:
                source.backup(target)
                result = target.execute("PRAGMA integrity_check").fetchone()
                if result is None or result[0] != "ok":
                    raise sqlite3.DatabaseError(f"backup integrity check failed: {result}")
                target.commit()
        temporary.replace(destination)
        return destination
    finally:
        if temporary.exists():
            temporary.unlink()


def _configured_database_path() -> Path:
    url = make_url(get_settings().database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise ValueError("consistent local backup currently supports file-backed SQLite only")
    path = Path(url.database)
    return path if path.is_absolute() else Path.cwd() / path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        help="destination file (default: data/backups/enem-<UTC timestamp>.db)",
    )
    args = parser.parse_args()
    destination = args.output or (
        Path("data/backups") / f"enem-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.db"
    )
    backup = backup_sqlite(_configured_database_path(), destination)
    print(backup)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
