"""Opening a catalog: a new one, one written by Videx 0.13, and ones that must be refused."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import select

from conftest import dispose
from videx.server import catalog
from videx.server.db import SCHEMA_VERSION, File, Video, open_catalog, upgrade

HASH = "ab" * 32
OLD_ROWS = f"""
INSERT INTO videos VALUES (1, 'Kept', 'old notes', 'not_clip', NULL, 3);
INSERT INTO videos VALUES (2, 'Part', NULL, 'clip', 1, 1);
INSERT INTO videos VALUES (3, 'Combined', NULL, 'unknown', NULL, 1);
UPDATE sqlite_sequence SET seq = 7 WHERE name = 'videos';
INSERT INTO video_components VALUES (9, 3, 2, 0, 'opening');
INSERT INTO files (id, video_id, hash_algorithm, full_hash, byte_size, assessment, notes,
                   width, height, revision)
    VALUES (1, 1, 'blake3', '{HASH}', 10, 'kept', 'a note', 1920, 1080, 2);
INSERT INTO files (id, video_id, assessment, revision) VALUES (2, NULL, 'unreviewed', 1);
INSERT INTO file_parents VALUES (2, 1);
INSERT INTO file_filenames VALUES (1, 'kept.mkv');
INSERT INTO origins VALUES (1, 'website', 'example.org');
INSERT INTO origins VALUES (2, 'url', 'https://example.org/a');
INSERT INTO file_origins VALUES (1, 1, 'mirror', 'second try', 0);
INSERT INTO file_origins VALUES (1, 2, NULL, NULL, 0);
INSERT INTO file_origin_filenames VALUES (1, 1, 'kept.mkv');
INSERT INTO rename_events VALUES ('e1', 1, 'old.mkv', 'kept.mkv', 5);
INSERT INTO browser_sessions VALUES ('t', 'g', 1, 2);
"""


def _legacy(path: Path) -> None:
    script = (Path(__file__).parent / "legacy_schema.sql").read_text() + OLD_ROWS
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(script)


def test_a_new_catalog_is_created(tmp_path: Path) -> None:
    sessions = open_catalog(tmp_path / "new.sqlite3")
    with sessions.begin() as session:
        assert session.scalars(select(Video)).all() == []
    dispose(sessions)
    upgrade(tmp_path / "new.sqlite3")  # Already current: nothing to do.


def test_a_013_catalog_keeps_everything(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    _legacy(path)
    sessions = open_catalog(path)
    with sessions.begin() as session:
        assert [v.name for v in session.scalars(select(Video).order_by(Video.id))] == [
            "Kept",
            "Part",
            "Combined",
        ]
        kept = catalog.get_file(session, 1)
        assert (kept.full_hash, kept.width, kept.assessment) == (HASH, 1920, "kept")
        assert kept.notes == ("a note\nOrigin example.org (mirror) second try names: kept.mkv")
        assert catalog.origins_of(session, 1) == ["example.org", "https://example.org/a"]
        assert catalog.parent_ids(session, 2) == [1]
        assert catalog.names_of(session, 1) == ["kept.mkv"]
        assert [c.notes for c in catalog.components_of(session, 3)] == ["opening"]
        assert [e.event_id for e in catalog.history(session, 1)] == ["e1"]
        assert session.get(File, 2) is not None
        session.add(Video(name="New"))
        session.flush()
        numbers = session.scalars(select(Video.id)).all()
    dispose(sessions)
    assert max(numbers) == 8  # Deleted video numbers stay unused.
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert not tables & {"alembic_version", "browser_sessions", "origins"}


def test_other_databases_are_refused(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign.sqlite3"
    with closing(sqlite3.connect(foreign)) as conn:
        conn.execute("CREATE TABLE notes (text TEXT)")
    with pytest.raises(RuntimeError, match="not a Videx catalog"):
        upgrade(foreign)

    newer = tmp_path / "newer.sqlite3"
    with closing(sqlite3.connect(newer)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError, match="newer Videx"):
        upgrade(newer)

    revision = tmp_path / "revision.sqlite3"
    _legacy(revision)
    with closing(sqlite3.connect(revision)) as conn, conn:
        conn.execute("UPDATE alembic_version SET version_num = '0000'")
    with pytest.raises(RuntimeError, match="not 0001"):
        upgrade(revision)
    with closing(sqlite3.connect(revision)) as conn:  # Nothing was changed.
        assert conn.execute("SELECT count(*) FROM browser_sessions").fetchone() == (1,)
