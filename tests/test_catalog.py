"""Catalog rules: collecting, links between files and videos, deletion, and previewed actions."""

from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from videx.server import actions, catalog
from videx.server.actions import Blocked, Ready
from videx.server.db import File, Video
from videx.wire import CollectItem, CollectRequest, Fingerprint, RenameReport, Technical

HD = Technical(video_codec="h264", width=1920, height=1080, duration_us=10)


def _fingerprint(n: int) -> Fingerprint:
    return Fingerprint(full_hash=f"{n:064x}", byte_size=n)


def _add(session: Session, n: int, technical: Technical = HD, origin: str | None = None) -> File:
    item = CollectItem(fingerprint=_fingerprint(n), filename=f"{n}.mkv", technical=technical)
    (collected,) = catalog.collect(session, CollectRequest(items=[item], origin=origin))
    return catalog.get_file(session, collected.file_id)


def _video(session: Session, name: str = "Movie") -> Video:
    video = Video(name=name)
    session.add(video)
    session.flush()
    return video


def _apply(plan: actions.Plan) -> list[str]:
    assert isinstance(plan, Ready), plan
    plan.apply()
    return plan.changes


def test_collect_creates_once_and_keeps_known_values(session: Session) -> None:
    first = _add(session, 1, origin="example.org")
    item = CollectItem(
        fingerprint=_fingerprint(1),
        filename="other name.mkv",
        technical=Technical(video_codec="hevc", width=1280, height=720, container="matroska"),
    )
    (again,) = catalog.collect(session, CollectRequest(items=[item]))
    assert (again.file_id, again.created) == (first.id, False)
    assert again.warnings == [
        "The catalog keeps video stream ('h264', 1920, 1080, None); "
        "this copy has ('hevc', 1280, 720, None)."
    ]
    assert (first.container, first.width) == ("matroska", 1920)  # Unknown values are filled.
    assert catalog.names_of(session, first.id) == ["1.mkv", "other name.mkv"]
    assert catalog.origins_of(session, first.id) == ["example.org"]


def test_prefix_length_grows_past_a_shared_prefix(session: Session) -> None:
    first = "3fa9c1d2ab" + "0" * 54
    second = "3fa9c1d2ab" + "1" * 54
    for n, full_hash in enumerate((first, second), start=1):
        fingerprint = Fingerprint(full_hash=full_hash, byte_size=n)
        item = CollectItem(fingerprint=fingerprint, filename="x.mkv")
        catalog.collect(session, CollectRequest(items=[item]))
    assert catalog.prefix_length(session, first) == 11
    assert catalog.prefix_length(session, "f" * 64) == 8


def test_rename_reports_are_recorded_once(session: Session) -> None:
    file = _add(session, 1)
    report = RenameReport(
        event_id="0" * 8 + "-0000-0000-0000-" + "0" * 12,
        fingerprint=_fingerprint(1),
        previous_filename="1.mkv",
        new_filename="new.mkv",
        completed_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    catalog.report_rename(session, report)
    catalog.report_rename(session, report)
    assert [e.new_filename for e in catalog.history(session, file.id)] == ["new.mkv"]
    assert catalog.file_infos(session, [file.id])[0].restorable == ["1.mkv"]
    with pytest.raises(catalog.MissingError):
        catalog.report_rename(session, report.model_copy(update={"fingerprint": _fingerprint(2)}))


def test_file_parents_refuse_cycles_and_extra_parents(session: Session) -> None:
    a, b, c = _add(session, 1), _add(session, 2), _add(session, 3)
    catalog.set_parents(session, b, "reencode", {a.id})
    with pytest.raises(catalog.RefusedError, match="own ancestor"):
        catalog.set_parents(session, a, "remux", {b.id})
    with pytest.raises(catalog.RefusedError, match="at most one"):
        catalog.set_parents(session, c, "reencode", {a.id, b.id})
    with pytest.raises(catalog.RefusedError, match="derived"):
        catalog.set_parents(session, c, None, {a.id})
    catalog.set_parents(session, c, "assembly", {a.id, b.id})
    assert catalog.child_ids(session, a.id) == [b.id, c.id]
    with pytest.raises(catalog.RefusedError, match="parent of"):
        catalog.delete_file(session, a)


def test_video_links_refuse_cycles(session: Session) -> None:
    whole, part = _video(session, "Whole"), _video(session, "Part")
    catalog.set_components(session, whole, [(part.id, "first"), (part.id, None)])
    assert [c.notes for c in catalog.components_of(session, whole.id)] == ["first", None]
    with pytest.raises(catalog.RefusedError, match="part or source of itself"):
        catalog.set_source(session, part, "clip", whole.id)
    with pytest.raises(catalog.RefusedError, match="Only a clip"):
        catalog.set_source(session, part, "not_clip", whole.id)
    with pytest.raises(catalog.RefusedError, match=f"used by v{whole.id}"):
        catalog.delete_video(session, part)
    with pytest.raises(catalog.MissingError):
        catalog.set_components(session, whole, [(99, None)])


def test_replace_rejects_a_superseded_source_left_without_an_encode(session: Session) -> None:
    video = _video(session)
    source, encode, better = _add(session, 1), _add(session, 2), _add(session, 3)
    for file in (source, encode, better):
        file.video_id = video.id
    catalog.set_parents(session, encode, "reencode", {source.id})
    assert _apply(actions.plan_keep_encode(session, encode)) == [
        "#1: unreviewed → superseded (its source)",
        "#2: unreviewed → kept (accepted encode)",
    ]
    assert _apply(actions.plan_replace(session, encode, better)) == [
        "#1: superseded → rejected (superseded source with no accepted encode left)",
        "#2: kept → rejected (replaced)",
        "#3: unreviewed → kept (replacement)",
    ]
    assert isinstance(actions.plan_replace(session, better, better), Blocked)
    assert isinstance(actions.plan_keep_encode(session, better), Blocked)


def test_keep_one_is_refused_when_the_page_was_stale(session: Session) -> None:
    video = _video(session)
    keep, other = _add(session, 1), _add(session, 2)
    other.video_id = video.id
    plan = actions.plan_keep_one(session, video, keep, [other.id], "kept")
    other.assessment = "kept"
    assert isinstance(actions.plan_keep_one(session, video, keep, [other.id], "kept"), Blocked)
    other.assessment = "unreviewed"
    assert _apply(plan)[0] == f"#1 is assigned to v{video.id}"
    assert (keep.video_id, keep.assessment, other.assessment) == (video.id, "kept", "rejected")


def test_merge_moves_everything_and_blocks_conflicts(session: Session) -> None:
    survivor, duplicate, whole = _video(session, "A"), _video(session, "B"), _video(session, "C")
    clip = _video(session, "Clip")
    file = _add(session, 1)
    file.video_id = duplicate.id
    duplicate.notes = "from B"
    catalog.set_source(session, clip, "clip", duplicate.id)
    catalog.set_components(session, whole, [(duplicate.id, None)])
    assert _apply(actions.plan_merge_videos(session, duplicate, survivor)) == [
        f"File #1 moves to v{survivor.id}",
        f"Clip v{clip.id} gets source v{survivor.id}",
        f"v{whole.id} lists v{survivor.id} instead of v{duplicate.id}",
        f"v{survivor.id} takes the notes of v{duplicate.id}",
        f"v{duplicate.id} is deleted; its number is never used again",
    ]
    session.flush()
    assert (file.video_id, clip.source_video_id) == (survivor.id, survivor.id)
    assert survivor.notes == "from B"
    assert session.get(Video, duplicate.id) is None

    clip.notes, whole.notes = "x", "y"
    assert isinstance(actions.plan_merge_videos(session, clip, whole), Blocked)
    assert isinstance(actions.plan_merge_videos(session, whole, survivor), Blocked)  # Cycle.
    assert isinstance(actions.plan_merge_videos(session, whole, whole), Blocked)
