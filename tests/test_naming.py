"""Proposed names: tags corrected in place, appended when known, kept with a warning when not."""

from dataclasses import replace

import pytest

from videx.server.naming import Facts, buckets, propose
from videx.wire import RenameBlocked, RenameReady, RenameUnchanged

HASH = "3fa9c1d2" + "0" * 56
FACTS = Facts(
    video_id=12,
    full_hash=HASH,
    prefix_length=8,
    width=1920,
    height=1080,
    scan_type="progressive",
    video_codec="h264",
    clip_classification="not_clip",
)
ID = "[vx-v12-3fa9c1d2]"
UNKNOWN_SCAN = replace(FACTS, scan_type=None)
PHONE = replace(FACTS, width=1080, height=1920, clip_classification="clip")
TAPE = replace(FACTS, width=640, height=480, scan_type="interlaced", video_codec="mpeg2video")
NOTHING = replace(FACTS, width=None, height=None, video_codec=None, clip_classification="unknown")


@pytest.mark.parametrize(
    ("name", "facts", "new"),
    [
        ("Movie.mkv", FACTS, f"Movie [1080p][x264]{ID}.mkv"),
        ("Movie [720p] extra.mkv", FACTS, f"Movie [1080p] extra [x264]{ID}.mkv"),
        ("Movie [H.264] [1080p].mkv", FACTS, f"Movie [H.264] [1080p]{ID}.mkv"),
        ("Movie [vertical].mkv", FACTS, f"Movie [1080p][x264]{ID}.mkv"),
        ("Phone.mp4", PHONE, f"Phone [1080p][x264][vertical][clip]{ID}.mp4"),
        ("Tape.avi", TAPE, f"Tape [480i]{ID}.avi"),
        ("Movie [vx-v3-3fa9c1d2] cut.mkv", FACTS, f"Movie {ID} cut [1080p][x264].mkv"),
        ("Movie [vx-v12-ffffffff].mkv", FACTS, f"Movie [1080p][x264]{ID}.mkv"),
        ("noextension", FACTS, f"noextension [1080p][x264]{ID}"),
    ],
)
def test_ready(name: str, facts: Facts, new: str) -> None:
    plan = propose(name, facts)
    assert isinstance(plan, RenameReady)
    assert plan.new_filename == new


def test_unchanged_keeps_a_longer_valid_prefix() -> None:
    for name in (f"Movie [1080p][x264]{ID}.mkv", "Movie [1080p][x264][vx-v12-3fa9c1d200].mkv"):
        assert propose(name, FACTS) == RenameUnchanged(warnings=[])


def test_unknown_facts_keep_tags_with_a_warning() -> None:
    plan = propose("Movie [720p].mkv", UNKNOWN_SCAN)
    assert plan == RenameReady(
        new_filename=f"Movie [720p][x264]{ID}.mkv",
        warnings=["Kept [720p]: dimensions or scan type unknown."],
    )
    plan = propose("Old [clip].avi", NOTHING)
    assert isinstance(plan, RenameReady)
    assert plan.new_filename == f"Old [clip]{ID}.avi"
    assert "Technical metadata is incomplete" in plan.warnings[-1]


def test_stale_identity_is_reported() -> None:
    plan = propose("Movie [vx-v3-3fa9c1d2] cut.mkv", FACTS)
    assert isinstance(plan, RenameReady)
    assert plan.warnings == ["Replaces the stale tag [vx-v3-3fa9c1d2]."]


@pytest.mark.parametrize(
    ("name", "facts", "reason"),
    [
        ("Movie [720p][1080p].mkv", UNKNOWN_SCAN, "Conflicting resolution tags"),
        ("Movie [vx-v1].mkv", FACTS, "malformed"),
        (f"Movie {ID} {ID}.mkv", FACTS, "second"),
    ],
)
def test_blocked(name: str, facts: Facts, reason: str) -> None:
    plan = propose(name, facts)
    assert isinstance(plan, RenameBlocked)
    assert reason in plan.reasons[0]


@pytest.mark.parametrize(
    ("width", "height", "tags"),
    [
        (1920, 1080, ["1080p"]),
        (1920, 800, ["1080p"]),  # Cropped widescreen.
        (1080, 1920, ["1080p"]),
        (768, 576, ["576p"]),  # PAL at its display aspect ratio.
        (1000, 1000, []),
    ],
)
def test_buckets(width: int, height: int, tags: list[str]) -> None:
    assert [b.tag for b in buckets(width, height)] == tags
