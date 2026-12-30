"""Finding the offset between two copies of a video (``videx_collector.aligning``)."""

import random
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from videx_collector import aligning
from videx_collector.aligning import (
    FINE_CELLS,
    FINE_RATE,
    TICK_S,
    AligningCancelled,
    AligningError,
    Decoder,
    Source,
    Track,
    find_ffmpeg,
    find_offset,
    fine_offset,
    match,
    parse_source,
    track,
)

# ------------------------------------------------------------ matching tracks


def noise(seed: int, ticks: int, width: int = 9) -> list[tuple[float, ...]]:
    generator = random.Random(seed)  # noqa: S311
    return [tuple(generator.uniform(0, 9) for _ in range(width)) for _ in range(ticks)]


SHOW = noise(1, 1200)


@pytest.mark.parametrize(
    ("left", "right", "offset"),
    [
        (SHOW, noise(2, 300) + SHOW, 300),
        (noise(2, 300) + SHOW, SHOW, -300),
        (noise(2, 300) + SHOW, noise(3, 100) + SHOW, -200),
        (SHOW, SHOW, 0),
        # More in front wins over a short opening that both start with.
        (noise(4, 200) + SHOW, noise(4, 200) + noise(5, 400) + SHOW, 400),
    ],
)
def test_the_offset_is_where_most_matches(
    left: list[tuple[float, ...]], right: list[tuple[float, ...]], offset: int
) -> None:
    found = match(track(left), track(right))
    assert found is not None and found.offset == offset


def test_a_noisy_copy_still_matches() -> None:
    generator = random.Random(9)  # noqa: S311
    copy = [tuple(v * 1.5 + generator.gauss(0, 1.5) for v in row) for row in SHOW]
    found = match(track(SHOW), track(noise(2, 300) + copy))
    assert found is not None and found.offset == 300


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (SHOW, noise(2, 1200)),
        ([(0.0,) * 9] * 1200, [(0.0,) * 9] * 1200),  # Silence says nothing.
        (noise(6, 100) * 12, noise(2, 60) + noise(6, 100) * 12),  # A loop fits in many places.
        (SHOW, SHOW[:50]),  # Shorter than one piece.
        (SHOW, []),
    ],
)
def test_nothing_is_found_without_one_clear_offset(
    left: list[tuple[float, ...]], right: list[tuple[float, ...]]
) -> None:
    assert match(track(left), track(right)) is None


def pictures(seed: int, count: int) -> list[bytes]:
    """Moving pictures at 25 per second, each repeated to fill ``FINE_RATE``."""
    generator = random.Random(seed)  # noqa: S311
    size = FINE_CELLS[0] * FINE_CELLS[1]
    return [
        frame for _ in range(count) for frame in [generator.randbytes(size)] * (FINE_RATE // 25)
    ]


def test_pictures_give_the_offset_to_the_frame() -> None:
    frames = pictures(1, 60)
    assert fine_offset(frames[88:400], frames) == 88
    assert fine_offset(pictures(2, 40), frames) is None
    assert fine_offset([frames[0]] * 300, [frames[0]] * 480) is None  # Nothing moves.
    assert fine_offset(frames, frames[:100]) is None


# ------------------------------------------------------------ reading a file's streams


def test_the_video_stream_is_found_beside_a_cover() -> None:
    path = Path("a.ts")
    report = {
        "format": {"format_name": "mpegts", "duration": "61.5", "start_time": "1.4"},
        "streams": [
            {"codec_type": "video", "start_time": "0", "disposition": {"attached_pic": 1}},
            {"codec_type": "audio", "start_time": "1.4"},
            {"codec_type": "video", "start_time": "1.5", "disposition": {"attached_pic": 0}},
        ],
    }
    assert parse_source(path, report) == Source(path, 61.5, True, True, 1.4, 1.5)
    bare = {"format": {"duration": "N/A"}, "streams": [{"codec_type": "video"}]}
    assert parse_source(path, bare) == Source(path, None, False, False, 0.0, 0.0)
    with pytest.raises(AligningError, match=r"a\.ts has no video"):
        _ = parse_source(path, {"streams": [{"codec_type": "audio"}]})


def test_ffmpeg_beside_ffprobe_is_preferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, beside = tmp_path / "ffprobe.exe", tmp_path / "ffmpeg.exe"
    located: dict[str, str] = {str(probe): str(probe), "ffmpeg": "/usr/bin/ffmpeg"}
    monkeypatch.setattr(shutil, "which", located.get)
    assert find_ffmpeg(str(probe)) == "/usr/bin/ffmpeg"
    _ = beside.write_bytes(b"")
    assert find_ffmpeg(str(probe)) == str(beside)


def test_an_ffmpeg_that_cannot_start_is_reported(tmp_path: Path) -> None:
    decoder = Decoder(str(tmp_path / "no-ffmpeg"), lambda: False)
    with pytest.raises(AligningError, match="could not run"):
        _ = decoder.sound(Source(tmp_path / "a.mkv", None, True, False, 0.0, 0.0), 30)


# ------------------------------------------------------------ how much is read

OPENING, EXTRA, REST = noise(11, 500), noise(12, 900), noise(13, 6000)


@pytest.mark.parametrize(
    ("before", "after", "searched", "offset"),
    [
        ([], [], [30], 0.0),
        (EXTRA[:200], [], [30], 10.0),
        (EXTRA, [], [30, 90], 45.0),  # The first part of the right file is all extra.
        # Both start with the same 25 seconds, so a short part would say they line up.
        (OPENING + EXTRA, [], [30, 90, 300], 45.0),
        # Longer at the end as well, so the lengths cannot confirm it.
        (EXTRA[:200], EXTRA, [30, 90, 300], 10.0),
    ],
)
def test_no_more_is_read_than_settles_it(
    monkeypatch: pytest.MonkeyPatch,
    before: list[tuple[float, ...]],
    after: list[tuple[float, ...]],
    searched: list[int],
    offset: float,
) -> None:
    show = OPENING + REST
    rows = {"a.mkv": show, "b.mkv": before + (REST if len(before) > 900 else show) + after}
    lengths: list[float] = []

    def source(_ffprobe: str, path: Path) -> Source:
        return Source(path, len(rows[path.name]) * TICK_S, True, False, 0.0, 0.0)

    def sound(_self: Decoder, source: Source, length: float) -> Track:
        if source.path.name == "a.mkv":
            lengths.append(length)
        return track(rows[source.path.name][: round(length / TICK_S)])

    def fine_pictures(*_args: object) -> list[bytes]:
        return []

    monkeypatch.setattr(aligning, "_source", source)
    monkeypatch.setattr(Decoder, "sound", sound)
    monkeypatch.setattr(Decoder, "fine_pictures", fine_pictures)
    found = find_offset("ffprobe", "ffmpeg", Path("a.mkv"), Path("b.mkv"), lambda: False)
    assert found == pytest.approx(offset)
    assert lengths == searched


# ------------------------------------------------------------ real files

SHOW_S, INTRO_S = 16, 5

type MakeVideo = Callable[..., Path]


@pytest.fixture
def make_video(tmp_path: Path) -> MakeVideo:
    """Write a video of ``SHOW_S`` seconds, with an intro before it when ``intro``."""

    def make(name: str, *options: str, intro: bool = False, look: str = "null") -> Path:
        # Both sources are the same on every run: a fractal zoom, and noise that swells.
        show = f"mandelbrot=s=320x240:r=25:end_scale=0.01:end_pts=200,trim=0:{SHOW_S}"
        sound = "anoisesrc=c=pink:seed=7:r=48000,tremolo=f=0.7:d=0.9,"
        sound += f"aphaser=speed=0.3,atrim=0:{SHOW_S}"
        graph = f"{show},setsar=1[sv];{sound}[sa];"
        if intro:
            graph += (
                f"testsrc2=s=320x240:r=25:d={INTRO_S},setsar=1[iv];"
                f"sine=f=440:r=48000:d={INTRO_S}[ia];"
                "[iv][ia][sv][sa]concat=n=2:v=1:a=1[cv][a];"
            )
        else:
            graph += "[sv]null[cv];[sa]anull[a];"
        path = tmp_path / name
        command = ["ffmpeg", "-v", "error", "-y", "-filter_complex", f"{graph}[cv]{look}[v]"]
        command += ["-map", "[v]", "-map", "[a]", "-c:v", "mpeg4", "-q:v", "6", *options]
        _ = subprocess.run([*command, str(path)], check=True)
        return path

    return make


def offset_between(left: Path, right: Path) -> float | None:
    return find_offset("ffprobe", "ffmpeg", left, right, lambda: False)


@pytest.mark.ffmpeg
def test_an_intro_is_measured_to_the_frame(make_video: MakeVideo) -> None:
    plain = make_video("plain.mkv")
    # Another container, size, brightness and sound codec, and timestamps that do not start at 0.
    look = "scale=240:180,lutyuv=y=val*0.8+20"
    other = make_video("intro.ts", "-c:a", "aac", intro=True, look=look)
    assert offset_between(plain, other) == pytest.approx(INTRO_S, abs=0.03)
    assert offset_between(other, plain) == pytest.approx(-INTRO_S, abs=0.03)


@pytest.mark.ffmpeg
def test_pictures_are_compared_without_sound(make_video: MakeVideo) -> None:
    plain = make_video("plain.mkv", "-an")
    other = make_video("intro.mp4", intro=True)
    assert offset_between(plain, other) == pytest.approx(INTRO_S, abs=0.03)


@pytest.mark.ffmpeg
def test_files_of_the_same_length_only_have_their_sound_compared(
    make_video: MakeVideo, monkeypatch: pytest.MonkeyPatch
) -> None:
    excerpt = ("-t", "14")
    a, b = make_video("a.mkv", *excerpt), make_video("b.mkv", *excerpt, intro=True)
    assert offset_between(a, b) == pytest.approx(INTRO_S, abs=0.03)
    copy, silent = make_video("copy.mkv", *excerpt), make_video("silent.mkv", *excerpt, "-an")

    def no_pictures(*_args: object) -> None:
        pytest.fail("Decoded pictures")

    monkeypatch.setattr(Decoder, "pictures", no_pictures)
    monkeypatch.setattr(Decoder, "fine_pictures", no_pictures)
    assert offset_between(a, copy) == 0.0
    assert offset_between(a, silent) == 0.0


@pytest.mark.ffmpeg
def test_lining_up_can_be_cancelled(make_video: MakeVideo) -> None:
    a, b = make_video("a.mkv"), make_video("b.mkv", intro=True)
    with pytest.raises(AligningCancelled):
        _ = find_offset("ffprobe", "ffmpeg", a, b, lambda: True)
