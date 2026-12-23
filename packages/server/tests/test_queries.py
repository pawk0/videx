"""Query helpers: batched lookups match single ones, and prefix lookups use an index."""

from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from videx_server.db.models import File, FileFilename, FileParent, Video
from videx_server.services import pick, reads, renames
from videx_server.services import queries as q
from videx_server.services.context import Services


def _catalog(services: Services) -> tuple[int, int, int, int]:
    """Two videos (one empty), a file with two names and a parent, and a nameless file."""
    with services.database.write() as session:
        empty, used = Video(name="Empty", revision=1), Video(name="Used", revision=1)
        session.add_all([empty, used])
        session.flush()
        named = File(
            video_id=used.id,
            assessment="kept",
            revision=1,
            hash_algorithm="blake3",
            full_hash="a" * 64,
        )
        nameless = File(video_id=used.id, assessment="unreviewed", revision=1, byte_size=10)
        session.add_all([named, nameless])
        session.flush()
        session.add_all(
            [
                FileFilename(file_id=named.id, filename="b.mkv"),
                FileFilename(file_id=named.id, filename="A.mkv"),
                FileParent(child_file_id=nameless.id, parent_file_id=named.id),
            ]
        )
        return empty.id, used.id, named.id, nameless.id


def test_batched_lookups_match_single_lookups(services: Services) -> None:
    empty, used, named, nameless = _catalog(services)
    with services.database.read() as session:
        assert q.first_filenames(session, [named, nameless, named]) == {
            named: q.filenames_of(session, named)[0],
            nameless: "",
        }
        assert q.first_filenames(session, [named]) == {named: "A.mkv"}
        assert q.video_names(session, [used, None, empty]) == {used: "Used", empty: "Empty"}
        assert q.file_counts(session, [empty, used]) == {empty: 0, used: 2}
        assert q.parent_ids_by_file(session, [named, nameless]) == {
            named: q.parent_ids_of(session, named),
            nameless: q.parent_ids_of(session, nameless),
        }
        assert q.first_filenames(session, []) == {}
        assert q.video_names(session, [None]) == {}


PREFIX = "ab" * 4


def _min_unique_prefix(session: Session) -> None:
    renames.min_unique_prefix(session, 1, PREFIX * 8)


def _files_with_prefix(session: Session) -> None:
    reads.files_with_prefix(session, PREFIX)


def _pick(session: Session) -> None:
    pick.files(session, PREFIX)


@pytest.mark.parametrize("lookup", [_min_unique_prefix, _files_with_prefix, _pick])
def test_hash_prefix_lookups_use_the_index(
    services: Services, lookup: Callable[[Session], None]
) -> None:
    executed: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        if "files.full_hash >= " in statement:
            executed.append((statement, parameters))

    engine = services.database.read_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        with services.database.read() as session:
            lookup(session)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    [(statement, parameters)] = executed
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters).all()
    plan = "\n".join(str(row[-1]) for row in rows)
    assert "INDEX ix_files_full_hash (full_hash>? AND full_hash<?)" in plan
    assert "SCAN" not in plan


def test_full_hash_starts_with_matches_only_the_prefix(services: Services) -> None:
    hashes = [start.ljust(64, end) for start, end in (("ab", "0"), ("ab", "f"), ("aa", "f"))]
    hashes.append("ac".ljust(64, "0"))
    with services.database.write() as session:
        files = [
            File(assessment="kept", revision=1, hash_algorithm="blake3", full_hash=full_hash)
            for full_hash in hashes
        ]
        session.add_all([*files, File(assessment="kept", revision=1)])
        session.flush()
        ids = [file.id for file in files]
    with services.database.read() as session:
        assert [f.id for f in reads.files_with_prefix(session, "ab")] == ids[:2]
        assert [f.id for f in reads.files_with_prefix(session, hashes[0])] == ids[:1]


def test_picker_finds_a_hash_prefix_typed_in_any_case(services: Services) -> None:
    with services.database.write() as session:
        file = File(
            assessment="kept", revision=1, hash_algorithm="blake3", full_hash="abcdef12" * 8
        )
        session.add(file)
        session.flush()
        expected = [f"#{file.id}"]
    with services.database.read() as session:
        for text in ("abcdef12", "ABCDEF12", " AbCdEf ", "[vx-v1-abcdef12]", "ABCDEF12" * 8):
            assert [choice.value for choice in pick.files(session, text)] == expected, text
        assert pick.files(session, "abcdef13") == []
