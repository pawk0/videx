import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine

from videx_server.db.engine import Database
from videx_server.db.migrate import alembic_config, upgrade
from videx_server.db.models import Base


def test_migrations_match_models(tmp_path: Path) -> None:
    database = Database(tmp_path / "catalog.sqlite3")
    try:
        upgrade(database)
        with database.read_engine.connect() as connection:
            context = MigrationContext.configure(connection, opts={"compare_type": True})
            assert compare_metadata(context, Base.metadata) == []
    finally:
        database.dispose()


def test_foreign_keys_are_enforced(tmp_path: Path) -> None:
    database = Database(tmp_path / "catalog.sqlite3")
    try:
        upgrade(database)
        with database.read_engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        database.dispose()


def _schema(path: Path) -> dict[tuple[str, str], str]:
    # sqlite3's own context manager commits but does not close the connection.
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT type, name, sql FROM sqlite_master"
            " WHERE name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
        ).fetchall()
    return {(kind, name): re.sub(r"\s+", " ", sql or "").strip() for kind, name, sql in rows}


def test_migrations_create_the_models_ddl(tmp_path: Path) -> None:
    """Stricter than ``compare_metadata``, which ignores CHECK constraints and their names."""
    database = Database(tmp_path / "migrated.sqlite3")
    try:
        upgrade(database)
    finally:
        database.dispose()
    engine = create_engine(f"sqlite:///{tmp_path / 'created.sqlite3'}")
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    assert _schema(tmp_path / "migrated.sqlite3") == _schema(tmp_path / "created.sqlite3")


def test_adding_timestamp_gaps_keeps_stored_detections(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite3"
    database = Database(path)
    try:
        upgrade(database, "0002")
    finally:
        database.dispose()
    # sqlite3 leaves foreign keys off, so the set needs no file row here.
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT INTO file_detection_sets VALUES (1, 1, 1)")
        connection.execute("INSERT INTO file_detections VALUES (1, 'truncated', '{\"a\":1}', 1)")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO file_detections VALUES (1, 'timestamp_gaps', '{}', 0)")
    database = Database(path)
    try:
        upgrade(database, "0003")
    finally:
        database.dispose()
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT INTO file_detections VALUES (1, 'timestamp_gaps', '{}', 0)")
        rows = connection.execute("SELECT * FROM file_detections ORDER BY code").fetchall()
    assert rows == [(1, "timestamp_gaps", "{}", 0), (1, "truncated", '{"a":1}', 1)]


def test_adding_the_segment_checks_keeps_stored_detections(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite3"
    database = Database(path)
    try:
        upgrade(database, "0003")
    finally:
        database.dispose()
    new_codes = ("missing_fragments", "continuity_breaks")
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT INTO file_detection_sets VALUES (1, 2, 1)")
        connection.execute("INSERT INTO file_detections VALUES (1, 'timestamp_gaps', '{}', 1)")
        for code in new_codes:
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO file_detections VALUES (1, ?, '{}', 0)", (code,))
    database = Database(path)
    try:
        upgrade(database, "0004")
    finally:
        database.dispose()
    with closing(sqlite3.connect(path)) as connection, connection:
        for code in new_codes:
            connection.execute("INSERT INTO file_detections VALUES (1, ?, '{}', 0)", (code,))
        rows = connection.execute("SELECT * FROM file_detections ORDER BY code").fetchall()
    assert rows == [
        (1, "continuity_breaks", "{}", 0),
        (1, "missing_fragments", "{}", 0),
        (1, "timestamp_gaps", "{}", 1),
    ]


def _downgrade(database: Database, revision: str) -> None:
    config = alembic_config()
    with database.write_engine.connect() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, revision)
        connection.commit()


def test_splitting_the_checks_version_keeps_each_set_for_both_groups(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite3"
    database = Database(path)
    try:
        upgrade(database, "0004")
    finally:
        database.dispose()
    with closing(sqlite3.connect(path)) as connection, connection:
        for file_id in (1, 2):
            connection.execute(
                "INSERT INTO files (id, assessment, revision) VALUES (?, 'unreviewed', 1)",
                (file_id,),
            )
        connection.execute("INSERT INTO file_detection_sets VALUES (1, 7, 1)")
        connection.execute("INSERT INTO file_detection_sets VALUES (2, 6, 0)")
        connection.execute("INSERT INTO file_detections VALUES (1, 'audio_missing', '{}', 1)")
        connection.execute("INSERT INTO file_detections VALUES (2, 'timestamp_gaps', '{}', 0)")
    database = Database(path)
    try:
        upgrade(database)
    finally:
        database.dispose()
    with closing(sqlite3.connect(path)) as connection, connection:
        sets = connection.execute("SELECT * FROM file_detection_sets ORDER BY file_id").fetchall()
        rows = connection.execute("SELECT * FROM file_detections ORDER BY file_id").fetchall()
        with pytest.raises(sqlite3.IntegrityError):  # No group ran.
            connection.execute("INSERT INTO file_detection_sets (file_id) VALUES (3)")
        with pytest.raises(sqlite3.IntegrityError):  # A version without its completeness.
            connection.execute(
                "INSERT INTO file_detection_sets (file_id, probe_version) VALUES (3, 1)"
            )
        # One group that ran is enough; the file has detections from earlier.
        connection.execute(
            "UPDATE file_detection_sets SET probe_version = NULL,"
            " probe_complete = NULL WHERE file_id = 2"
        )
    assert sets == [(1, 7, 1, 7, 1), (2, 6, 0, 6, 0)]
    assert rows == [(1, "audio_missing", "{}", 1), (2, "timestamp_gaps", "{}", 0)]
    database = Database(path)
    try:
        _downgrade(database, "0004")
    finally:
        database.dispose()
    with closing(sqlite3.connect(path)) as connection:
        sets = connection.execute("SELECT * FROM file_detection_sets ORDER BY file_id").fetchall()
        rows = connection.execute("SELECT * FROM file_detections ORDER BY file_id").fetchall()
    assert sets == [(1, 7, 1), (2, 6, 0)]
    assert rows == [(1, "audio_missing", "{}", 1), (2, "timestamp_gaps", "{}", 0)]


@pytest.mark.parametrize(
    ("before", "revision", "code", "complete_after"),
    [("0007", "0008", "unreadable", 1), ("0008", "0009", "repeated_video", 0)],
)
def test_adding_a_code_keeps_stored_detections(
    tmp_path: Path, before: str, revision: str, code: str, complete_after: int
) -> None:
    path = tmp_path / "catalog.sqlite3"

    def migrate(revision: str, *, down: bool = False) -> None:
        database = Database(path)
        try:
            (_downgrade if down else upgrade)(database, revision)
        finally:
            database.dispose()

    def rows() -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(path)) as connection:
            return connection.execute("SELECT * FROM file_detections ORDER BY code").fetchall()

    stored = (1, "truncated", '{"a":1}', 1)
    added = (1, code, "{}", 0)
    migrate(before)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT INTO file_detection_sets VALUES (1, 8, 0, 9, 1)")
        connection.execute("INSERT INTO file_detections VALUES (?, ?, ?, ?)", stored)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO file_detections VALUES (?, ?, ?, ?)", added)
    migrate(revision)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT INTO file_detections VALUES (?, ?, ?, ?)", added)
    assert rows() == sorted([stored, added], key=lambda row: row[1])
    migrate(before, down=True)
    assert rows() == [stored]
    # Without a finding of its read checks, a set is no longer complete.
    with closing(sqlite3.connect(path)) as connection:
        [complete] = connection.execute("SELECT read_complete FROM file_detection_sets").fetchone()
    assert complete == complete_after


def test_files_already_in_the_catalog_get_an_estimated_date(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite3"
    database = Database(path)
    try:
        upgrade(database, "0011")
    finally:
        database.dispose()
    with closing(sqlite3.connect(path)) as connection, connection:
        for file_id in (1, 2):
            connection.execute(
                "INSERT INTO files (id, assessment, revision) VALUES (?, 'unreviewed', 1)",
                (file_id,),
            )
        for origin_id, added_at in ((1, 2000), (2, 1000)):
            connection.execute(
                "INSERT INTO origins VALUES (?, 'website', ?)", (origin_id, f"site {origin_id}")
            )
            connection.execute(
                "INSERT INTO file_origins (file_id, origin_id, added_at) VALUES (1, ?, ?)",
                (origin_id, added_at),
            )
    database = Database(path)
    try:
        upgrade(database)
    finally:
        database.dispose()
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute("SELECT * FROM file_additions").fetchall()
    # The earliest origin's date; nothing for the file without an origin.
    assert rows == [(1, 1000, 1)]
