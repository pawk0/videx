"""Finding the offset between two copies of a video (``videx_collector.aligning``)."""

import random
import shutil
import subprocess
import threading
import time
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
    SoundFromStart,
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
        _ = decoder.sound(Source(tmp_path / "a.mkv", None, True, False, 0.0, 0.0), 0, 30)


# ------------------------------------------------------------ both files at once


@pytest.mark.parametrize("at_once", [False, True])
def test_both_files_are_read_at_once_only_when_allowed(at_once: bool) -> None:
    decoder = Decoder("ffmpeg", lambda: False, at_once=at_once)
    running: list[str] = []
    together: list[bool] = []
    meet = threading.Barrier(2)

    def read(name: str) -> str:
        running.append(name)
        if at_once:
            _ = meet.wait(10)
        together.append(len(running) == 2)
        if not at_once:
            running.remove(name)
        return name

    assert decoder.both(lambda: read("left"), lambda: read("right")) == ("left", "right")
    assert together == [at_once, at_once]


@pytest.mark.parametrize("failing", ["left", "right"])
def test_a_file_that_fails_stops_the_other(failing: str) -> None:
    decoder = Decoder("ffmpeg", lambda: False, at_once=True)
    stopped: list[str] = []

    def read(name: str) -> None:
        if name == failing:
            raise AligningError(f"{name} failed")
        deadline = time.monotonic() + 10
        while not decoder.cancelled():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        stopped.append(name)
        raise AligningCancelled

    with pytest.raises(AligningError, match=f"{failing} failed"):
        _ = decoder.both(lambda: read("left"), lambda: read("right"))
    assert stopped == ["right" if failing == "left" else "left"]


def test_cancelling_stops_both_files() -> None:
    decoder = Decoder("ffmpeg", lambda: True, at_once=True)

    def read() -> None:
        assert decoder.cancelled()
        raise AligningCancelled

    with pytest.raises(AligningCancelled):
        _ = decoder.both(read, read)


# ------------------------------------------------------------ how much is read

OPENING, EXTRA, SHOW_REST = noise(11, 500), noise(12, 900), noise(13, 6000)
LONG = OPENING + SHOW_REST  # 325 seconds.


@pytest.mark.parametrize(
    ("right", "searched", "checked", "offset"),
    [
        (LONG, [30], [], 0.0),
        (EXTRA[:200] + LONG, [30], [], 10.0),
        # The first part of the right file is all extra, but the lengths say where to look.
        (EXTRA + LONG, [30], [60], 45.0),
        # Both start with the same 25 seconds, so a short part says they line up.
        (OPENING + EXTRA + SHOW_REST, [30], [150, 60], 45.0),
        # The same 100 seconds.
        (LONG[:2000] + EXTRA + LONG[2000:], [30], [150, 60, 150], 45.0),
        # Longer at the end as well, so the lengths cannot confirm what the start says.
        (EXTRA[:200] + LONG + EXTRA, [30], [150, 300], 10.0),
        # Neither the start nor the lengths say where to look.
        (EXTRA + LONG + EXTRA[:200], [30, 90, 300], [60, 150], 45.0),
        (noise(14, 6500), [30, 90, 300], [60, 150], None),
        # Ends before the last place to check, and 115 seconds before the other file.
        (EXTRA[:200] + LONG[:4000], [30, 90, 300], [150, 60 + 115, 150 + 115], 10.0),
    ],
)
@pytest.mark.parametrize("swapped", [False, True])
def test_no_more_is_read_than_settles_it(
    monkeypatch: pytest.MonkeyPatch,
    right: list[tuple[float, ...]],
    searched: list[int],
    checked: list[int],
    offset: float | None,
    swapped: bool,
) -> None:
    rows = {"a.mkv": LONG, "b.mkv": right}
    searches: list[float] = []
    places: list[tuple[str, float]] = []

    def source(_ffprobe: str, path: Path) -> Source:
        return Source(path, len(rows[path.name]) * TICK_S, True, False, 0.0, 0.0)

    def up_to(self: SoundFromStart, length: float) -> Track:
        if self.source.path.name == "a.mkv":
            searches.append(length)
        return track(rows[self.source.path.name][: round(length / TICK_S)])

    def sound(_self: Decoder, source: Source, start: float, length: float) -> Track:
        places.append((source.path.name, start))
        first = round(start / TICK_S)
        return track(rows[source.path.name][first : first + round(length / TICK_S)])

    def fine_pictures(*_args: object) -> list[bytes]:
        return []

    monkeypatch.setattr(aligning, "_source", source)
    monkeypatch.setattr(SoundFromStart, "up_to", up_to)
    monkeypatch.setattr(Decoder, "sound", sound)
    monkeypatch.setattr(Decoder, "fine_pictures", fine_pictures)
    names = ("b.mkv", "a.mkv") if swapped else ("a.mkv", "b.mkv")
    found = find_offset("ffprobe", "ffmpeg", Path(names[0]), Path(names[1]), lambda: False)
    expected = -offset if swapped and offset is not None else offset
    assert found == (None if expected is None else pytest.approx(expected))
    assert searches == searched
    # The file without the extra part is read at the places themselves, or up to 2 s before.
    assert [round(start) for name, start in places if name == "a.mkv"] == [
        place - 2 * swapped for place in checked
    ]


# ------------------------------------------------------------ real files

SHOW_S, INTRO_S = 16, 5

type MakeVideo = Callable[..., Path]


@pytest.fixture
def make_video(tmp_path: Path) -> MakeVideo:
    """Write a video of ``show_s`` seconds, with ``intro`` seconds of something else before it."""

    def make(
        name: str,
        *options: str,
        intro: float = 0,
        look: str = "null",
        silent: bool = False,
        show_s: int = SHOW_S,
    ) -> Path:
        # Both sources are the same on every run: a fractal zoom, and noise that swells.
        show = f"mandelbrot=s=320x240:r=25:end_scale=0.01:end_pts=200,trim=0:{show_s}"
        sound = "anoisesrc=c=pink:seed=7:r=48000,tremolo=f=0.7:d=0.9,"
        sound += f"aphaser=speed=0.3,atrim=0:{show_s}"
        graph = f"{show},setsar=1[sv];{sound}[sa];"
        if intro:
            graph += (
                f"testsrc2=s=320x240:r=25:d={intro},setsar=1[iv];"
                f"sine=f=440:r=48000:d={intro}[ia];"
                "[iv][ia][sv][sa]concat=n=2:v=1:a=1[cv][a];"
            )
        else:
            graph += "[sv]null[cv];[sa]anull[a];"
        path = tmp_path / name
        command = ["ffmpeg", "-v", "error", "-y", "-filter_complex", f"{graph}[cv]{look}[v]"]
        # Without the filter, as -an does not leave out what is mapped from one.
        command[-1] += ";[a]anullsink" if silent else ""
        command += [
            "-map",
            "[v]",
            *([] if silent else ["-map", "[a]"]),
            "-c:v",
            "mpeg4",
            "-q:v",
            "6",
            *options,
        ]
        _ = subprocess.run([*command, str(path)], check=True)
        return path

    return make


@pytest.fixture(params=[False, True], ids=["one by one", "at once"])
def _at_once(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    different = bool(request.param)

    def on_different_disks(_one: Path, _other: Path) -> bool:
        return different

    monkeypatch.setattr(aligning, "on_different_disks", on_different_disks)


def offset_between(left: Path, right: Path) -> float | None:
    return find_offset("ffprobe", "ffmpeg", left, right, lambda: False)


@pytest.mark.ffmpeg
@pytest.mark.usefixtures("_at_once")
def test_an_intro_is_measured_to_the_frame(make_video: MakeVideo) -> None:
    plain = make_video("plain.mkv")
    # Another container, size, brightness and sound codec, and timestamps that do not start at 0.
    look = "scale=240:180,lutyuv=y=val*0.8+20"
    other = make_video("intro.ts", "-c:a", "aac", intro=INTRO_S, look=look)
    assert offset_between(plain, other) == pytest.approx(INTRO_S, abs=0.03)
    assert offset_between(other, plain) == pytest.approx(-INTRO_S, abs=0.03)


@pytest.mark.ffmpeg
@pytest.mark.usefixtures("_at_once")
def test_pictures_are_compared_without_sound(make_video: MakeVideo) -> None:
    plain = make_video("plain.mkv", silent=True)
    other = make_video("intro.mp4", intro=INTRO_S)
    assert offset_between(plain, other) == pytest.approx(INTRO_S, abs=0.03)


@pytest.mark.ffmpeg
def test_an_angle_that_players_ignore_does_not_tilt_the_pictures(
    make_video: MakeVideo, tmp_path: Path
) -> None:
    plain = make_video("plain.mp4", silent=True)
    other, tilted = make_video("intro.mp4", intro=INTRO_S, silent=True), tmp_path / "tilted.mp4"
    turn = ["ffmpeg", "-v", "error", "-display_rotation", "-18", "-i", str(other), "-c", "copy"]
    _ = subprocess.run([*turn, str(tilted)], check=True)
    assert offset_between(plain, tilted) == pytest.approx(INTRO_S, abs=0.03)


@pytest.mark.ffmpeg
def test_files_of_the_same_length_only_have_their_sound_compared(
    make_video: MakeVideo, monkeypatch: pytest.MonkeyPatch
) -> None:
    excerpt = ("-t", "14")
    a, b = make_video("a.mkv", *excerpt), make_video("b.mkv", *excerpt, intro=INTRO_S)
    assert offset_between(a, b) == pytest.approx(INTRO_S, abs=0.03)
    copy, silent = make_video("copy.mkv", *excerpt), make_video("silent.mkv", *excerpt, silent=True)

    def no_pictures(*_args: object) -> None:
        pytest.fail("Decoded pictures")

    monkeypatch.setattr(Decoder, "pictures", no_pictures)
    assert offset_between(a, silent) == 0.0  # A few seconds of pictures are enough.
    monkeypatch.setattr(Decoder, "fine_pictures", no_pictures)
    assert offset_between(a, copy) == 0.0


@pytest.mark.ffmpeg
@pytest.mark.parametrize("silent", [False, True])
def test_a_few_frames_more_at_the_start_are_found(make_video: MakeVideo, silent: bool) -> None:
    plain = make_video("plain.mkv", silent=silent, show_s=32)
    for frames in (1, 2, 13):
        more = frames / 25
        longer = make_video("longer.mkv", intro=more, silent=silent, show_s=32)
        assert offset_between(plain, longer) == pytest.approx(more, abs=0.01)
        assert offset_between(longer, plain) == pytest.approx(-more, abs=0.01)


@pytest.mark.ffmpeg
def test_silent_files_of_the_same_length_can_start_differently(make_video: MakeVideo) -> None:
    a = make_video("a.mkv", "-t", "14", silent=True)
    b = make_video("b.mkv", "-t", "14", intro=1.52, silent=True)
    assert offset_between(a, b) == pytest.approx(1.52, abs=0.01)


@pytest.mark.parametrize(
    ("at_places", "expected"),
    [
        ([0.0], 0.0),
        ([0.04, 0.045], 0.045),
        ([None, 0.04, 0.04], 0.04),
        ([0.08, 0.04, 0.08], 0.08),
        ([0.04, 0.0], 0.0),
        ([0.04, 0.12, -0.08], None),  # No two agree.
        ([None, 0.04, None], None),
    ],
)
def test_a_small_offset_must_be_seen_twice(
    monkeypatch: pytest.MonkeyPatch, at_places: list[float | None], expected: float | None
) -> None:
    source = Source(Path("a.mkv"), None, True, False, 0.0, 0.0)
    remaining = iter(at_places)

    def refine_at(*_args: object) -> float | None:
        return next(remaining)

    monkeypatch.setattr(aligning, "_refine_at", refine_at)
    decoder = Decoder("ffmpeg", lambda: False)
    places = [float(i) for i in range(len(at_places))]
    assert aligning._refine_near(decoder, source, source, places) == expected
    assert next(remaining, "all used") == "all used"


@pytest.mark.ffmpeg
@pytest.mark.usefixtures("_at_once")
def test_lining_up_can_be_cancelled(make_video: MakeVideo) -> None:
    a, b = make_video("a.mkv"), make_video("b.mkv", intro=INTRO_S)
    with pytest.raises(AligningCancelled):
        _ = find_offset("ffprobe", "ffmpeg", a, b, lambda: True)


@pytest.mark.ffmpeg
@pytest.mark.usefixtures("_at_once")
@pytest.mark.parametrize("other", ["intro.mkv", "intro.mp4", "intro.ts"])
def test_the_lengths_say_where_else_to_look(
    make_video: MakeVideo, monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    plain, longer = make_video("plain.mkv"), make_video(other, "-c:a", "aac", intro=INTRO_S)
    # The start of the longer file is all intro, and nothing more of it is read.
    monkeypatch.setattr(aligning, "SOUND_SEARCHES_S", (4,))
    monkeypatch.setattr(aligning, "LENGTH_CHECKS_S", (4,))
    monkeypatch.setattr(aligning, "CHECK_S", 9)
    assert offset_between(plain, longer) == pytest.approx(INTRO_S, abs=0.03)
    assert offset_between(longer, plain) == pytest.approx(-INTRO_S, abs=0.03)


@pytest.mark.ffmpeg
def test_sound_is_read_on_from_where_it_stopped(make_video: MakeVideo) -> None:
    source = Source(make_video("plain.mkv"), None, True, False, 0.0, 0.0)
    decoder = Decoder("ffmpeg", lambda: False)
    with SoundFromStart(decoder, source) as parts, SoundFromStart(decoder, source) as whole:
        first = parts.up_to(5)
        reading = parts.reading
        # Averaging, and comparing with what came before, each take some off.
        assert first.ticks == round(5 / TICK_S) - (aligning.SPAN - 1) - aligning.SPAN
        assert parts.up_to(12) == whole.up_to(12)
        assert parts.reading is reading
        # The file ends before.
        assert parts.up_to(60).ticks == pytest.approx(SHOW_S / TICK_S, abs=20)
    assert reading is not None and reading.process.returncode is not None


@pytest.mark.ffmpeg
def test_a_file_that_cannot_be_read_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "a.mkv"
    _ = path.write_bytes(b"not a video")
    source = Source(path, None, True, False, 0.0, 0.0)
    decoder = Decoder("ffmpeg", lambda: False)
    with (
        SoundFromStart(decoder, source) as sound,
        pytest.raises(AligningError, match="could not read"),
    ):
        _ = sound.up_to(30)
    # Further on in a file whose start was read, it only means that nothing is found there.
    assert decoder.sound(source, 60, 20).ticks == 0
