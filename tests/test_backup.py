from __future__ import annotations

import sqlite3

import pytest

from scripts.backup_database import backup_sqlite


def test_backup_is_a_valid_snapshot_and_refuses_to_overwrite(tmp_path):
    source = tmp_path / "source.db"
    destination = tmp_path / "backup.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        connection.execute("INSERT INTO sample VALUES ('persisted')")

    assert backup_sqlite(source, destination) == destination.resolve()

    with sqlite3.connect(destination) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT value FROM sample").fetchone()[0] == "persisted"

    with pytest.raises(FileExistsError):
        backup_sqlite(source, destination)
