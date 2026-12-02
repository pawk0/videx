"""Batched lookups used by listings: one query for many rows, same answers as one by one."""

from videx_server.db.models import File, FileFilename, FileParent, Video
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
