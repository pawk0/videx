from dataclasses import replace

import pytest

from videx_server.naming.config import DEFAULT_NAMING
from videx_server.naming.engine import NamingInput, propose, resolution_bucket

HASH = "3fa9c1d2" + "0" * 56


def name(
    filename: str,
    *,
    width: int | None = 1920,
    height: int | None = 1080,
    scan: str | None = "progressive",
    codec: str | None = "av1",
    clip: str = "not_clip",
    prefix: int = 8,
) -> tuple[str | None, list[str], list[str]]:
    result = propose(
        DEFAULT_NAMING,
        NamingInput(filename, 42, HASH, prefix, width, height, scan, codec, clip),
    )
    return (
        result.new_filename,
        [b.code for b in result.blockers],
        [w.code for w in result.warnings],
    )


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [
        (1920, 1080, {"1080p"}),
        (1080, 1920, {"1080p"}),
        (1440, 1080, {"1080p"}),
        (1920, 800, {"1080p"}),
        (1280, 720, {"720p"}),
        (1900, 1070, {"1080p"}),
        (1080, 1080, set()),
        (1440, 1000, set()),  # 4:3 entries get no cropped shortcut
        (640, 300, {"360p"}),
        (873, 480, {"480p"}),  # 720x480 at the ITU 40:33 ratio
        (655, 480, {"480p"}),  # 720x480 at the ITU 10:11 ratio
        (720, 480, set()),  # NTSC without its pixel aspect ratio applied
        (1024, 576, {"576p"}),
        (768, 576, {"576p"}),
        (1024, 430, {"576p"}),
        (1047, 576, {"576p"}),  # 720x576 at the ITU 16:11 ratio
        (787, 576, {"576p"}),  # 720x576 at DV's 59:54 ratio
        (720, 576, set()),  # PAL without its pixel aspect ratio applied
    ],
)
def test_resolution_buckets(width: int, height: int, expected: set[str]) -> None:
    assert resolution_bucket(DEFAULT_NAMING, width, height) == expected


def test_all_tags_appended_in_order() -> None:
    new, blockers, _ = name("original name.mkv", width=1080, height=1920, clip="clip")
    assert blockers == []
    assert new == "original name [1080p][AV1][vertical][clip][vx-v42-3fa9c1d2].mkv"


def test_idempotent() -> None:
    first, _, _ = name("original name.mkv")
    assert first is not None
    second, _, _ = name(first)
    assert second == first


def test_equivalent_codec_and_position_preserved() -> None:
    new, _, _ = name("[HEVC] show [1080p].mkv", codec="hevc")
    assert new == "[HEVC] show [1080p][vx-v42-3fa9c1d2].mkv"


def test_wrong_tags_corrected_in_place() -> None:
    new, _, _ = name("show [720p][x264][vertical][clip].mkv", codec="hevc")
    assert new == "show [1080p][x265][vx-v42-3fa9c1d2].mkv"


def test_uncertain_tags_preserved_with_warning() -> None:
    new, _, warnings = name(
        "show [720p][clip].mkv", width=None, height=None, scan=None, codec=None, clip="unknown"
    )
    assert new == "show [720p][clip] [vx-v42-3fa9c1d2].mkv".replace(" [vx", "[vx")
    assert "uncertain_tag_preserved" in warnings


def test_interlaced_footage_gets_an_interlaced_tag() -> None:
    new, _, _ = name("show.mkv", scan="interlaced", codec="h264")
    assert new == "show [1080i][x264][vx-v42-3fa9c1d2].mkv"
    hdv, _, _ = name("show.mkv", width=1440, scan="interlaced")
    assert hdv == "show [1080i][AV1][vx-v42-3fa9c1d2].mkv"
    pal, _, _ = name("show.mkv", width=1024, height=576, scan="interlaced")
    assert pal == "show [576i][AV1][vx-v42-3fa9c1d2].mkv"


def test_scan_type_corrects_resolution_tags_both_ways() -> None:
    new, _, _ = name("show [1080p].mkv", scan="interlaced")
    assert new == "show [1080i][AV1][vx-v42-3fa9c1d2].mkv"
    new, _, _ = name("show [1080I].mkv", scan="progressive")
    assert new == "show [1080p][AV1][vx-v42-3fa9c1d2].mkv"
    kept, _, _ = name("show [1080I].mkv", scan="interlaced")
    assert kept == "show [1080I][AV1][vx-v42-3fa9c1d2].mkv"


def test_interlaced_tag_uncertain_without_dimensions() -> None:
    new, _, warnings = name("show [1080p].mkv", width=None, height=None, scan="interlaced")
    assert new == "show [1080p][AV1][vx-v42-3fa9c1d2].mkv"
    assert "uncertain_tag_preserved" in warnings


def test_bucket_without_interlaced_tag_removes_the_tag() -> None:
    config = replace(
        DEFAULT_NAMING,
        resolutions=tuple(replace(b, interlaced_tag=None) for b in DEFAULT_NAMING.resolutions),
    )
    result = propose(
        config,
        NamingInput("show [1080p].mkv", 42, HASH, 8, 1920, 1080, "interlaced", "av1", "not_clip"),
    )
    assert result.new_filename == "show [AV1][vx-v42-3fa9c1d2].mkv"


def test_conflicting_uncertain_tags_block() -> None:
    _, blockers, _ = name("show [720p][1080p].mkv", scan=None)
    assert blockers == ["descriptive_tag_conflict"]


def test_identity_tag_rules() -> None:
    _, blockers, _ = name("a [vx-v1-3fa9c1d2][vx-v2-3fa9c1d2].mkv")
    assert blockers == ["identity_tag_ambiguous"]
    _, blockers, _ = name("a [vx-v1-zz].mkv")
    assert blockers == ["identity_tag_malformed"]
    stale, _, warnings = name("a [1080p][AV1][vx-v7-3fa9c1d2].mkv")
    assert stale == "a [1080p][AV1][vx-v42-3fa9c1d2].mkv"
    assert "identity_tag_stale" in warnings
    longer = "a [1080p][AV1][vx-v42-3fa9c1d200].mkv"
    assert name(longer)[0] == longer
    extended, _, _ = name("a [1080p][AV1][vx-v42-3fa9c1d2].mkv", prefix=10)
    assert extended == "a [1080p][AV1][vx-v42-3fa9c1d200].mkv"


def test_missing_metadata_still_gets_identity() -> None:
    new, blockers, warnings = name("plain.mp4", width=None, height=None, scan=None, codec=None)
    assert blockers == []
    assert new == "plain [vx-v42-3fa9c1d2].mp4"
    assert "metadata_missing" in warnings


def test_no_extension() -> None:
    new, _, _ = name("README")
    assert new == "README [1080p][AV1][vx-v42-3fa9c1d2]"


@pytest.mark.parametrize(
    ("filename", "scan", "expected", "warnings"),
    [
        # An unrecognized bracket is part of the descriptive name.
        (
            "Movie [extras].mkv",
            "progressive",
            "Movie [extras][1080p][AV1][vx-v42-3fa9c1d2].mkv",
            [],
        ),
        # Equal tags of one category collapse to the first.
        ("Movie [1080p] [1080P].mkv", "progressive", "Movie [1080p][AV1][vx-v42-3fa9c1d2].mkv", []),
        ("Movie.mkv", None, "Movie [AV1][vx-v42-3fa9c1d2].mkv", ["scan_type_unknown"]),
        # An identity tag inside the name stays where it is.
        (
            "Movie [vx-v42-3fa9c1d2] cut [1080p][AV1].mkv",
            "progressive",
            "Movie [vx-v42-3fa9c1d2] cut [1080p][AV1].mkv",
            [],
        ),
        (
            "Movie [vx-v7-3fa9c1d2] cut.mkv",
            "progressive",
            "Movie [vx-v42-3fa9c1d2] cut [1080p][AV1].mkv",
            ["identity_tag_stale"],
        ),
        # Nothing left of the name once a wrong tag goes: the new tags are the whole stem.
        ("[vertical].mkv", "progressive", "[1080p][AV1][vx-v42-3fa9c1d2].mkv", []),
    ],
)
def test_tag_placement(filename: str, scan: str | None, expected: str, warnings: list[str]) -> None:
    assert name(filename, scan=scan) == (expected, [], warnings)
