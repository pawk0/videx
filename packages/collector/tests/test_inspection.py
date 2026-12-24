import json
import re
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from videx_collector.collecting import VIDEO_EXTENSIONS
from videx_collector.inspection import Inspection, InspectionError, UnreadableFile, ffprobe, inspect
from videx_collector.inspection.ffprobe import FfprobeRun
from videx_collector.inspection.metadata import (
    EXTENSION_FORMATS,
    FRAME_SAMPLE_PACKETS,
    MISNAMED_EXTENSIONS,
    container_name,
    display_dimensions,
    distinct_frames,
    extension_warning,
    frame_probe_stream,
    frame_sample_intervals,
    from_ffprobe,
    misnamed_message,
    round_half_up,
    scan_type_from_frames,
    seconds_to_us,
    select_primary_stream,
)


def stream(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "codec_type": "video",
        "codec_name": "hevc",
        "width": 1920,
        "height": 1080,
        "field_order": "progressive",
        "disposition": {"default": 0, "attached_pic": 0},
    }
    base.update(fields)
    return base


def test_primary_stream_skips_cover_art_and_prefers_default() -> None:
    cover = stream(codec_name="mjpeg", disposition={"default": 1, "attached_pic": 1})
    first = stream(codec_name="h264")
    default = stream(codec_name="av1", disposition={"default": 1, "attached_pic": 0})
    second_default = stream(codec_name="vp9", disposition={"default": 1, "attached_pic": 0})
    chosen = select_primary_stream([{"codec_type": "audio"}, cover, first, default, second_default])
    assert chosen is not None and chosen["codec_name"] == "av1"
    no_default = select_primary_stream([cover, first])
    assert no_default is not None and no_default["codec_name"] == "h264"
    assert select_primary_stream([cover]) is None


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, (1920, 1080)),
        ({"sample_aspect_ratio": "4:3", "width": 1440}, (1920, 1080)),
        ({"sample_aspect_ratio": "0:1"}, (1920, 1080)),
        ({"side_data_list": [{"rotation": -90}]}, (1080, 1920)),
        ({"tags": {"rotate": "270"}}, (1080, 1920)),
        ({"side_data_list": [{"rotation": 45}]}, None),
        ({"width": 720, "height": 480, "sample_aspect_ratio": "8:9"}, (640, 480)),
        ({"width": 0}, None),
    ],
)
def test_display_dimensions(fields: dict[str, Any], expected: tuple[int, int] | None) -> None:
    assert display_dimensions(stream(**fields)) == expected


def test_rounding_is_half_up_once() -> None:
    assert round_half_up(Fraction(5, 2)) == 3
    assert round_half_up(Fraction(3, 2)) == 2
    # 853.5 → 854 (not banker's rounding to 854/853 depending on parity)
    assert display_dimensions(stream(width=711, height=480, sample_aspect_ratio="6:5")) == (
        853,
        480,
    )
    assert display_dimensions(stream(width=569, height=480, sample_aspect_ratio="3:2")) == (
        854,
        480,
    )


def test_duration_and_scan_and_container() -> None:
    assert seconds_to_us("120.000000") == 120_000_000
    assert seconds_to_us("0.0000005") == 1
    assert seconds_to_us("-1") is None
    assert seconds_to_us("N/A") is None
    assert container_name("mov,mp4,m4a,3gp,3g2,mj2", Path("a.mp4")) == "mp4"
    assert container_name("matroska,webm", Path("a.mkv")) == "matroska"
    assert container_name("matroska,webm", Path("a.webm")) == "webm"
    # An extension of another container says nothing: only the file's own brand can.
    iso = "mov,mp4,m4a,3gp,3g2,mj2"
    assert container_name(iso, Path("a.mkv")) == "mp4"
    assert container_name(iso, Path("a.mkv"), "isom") == "mp4"
    assert container_name(iso, Path("a.mkv"), "qt  ") == "mov"
    assert container_name(iso, Path("a.mp4"), "qt  ") == "mp4"
    assert container_name("matroska,webm", Path("a.mp4")) == "matroska"


@pytest.mark.parametrize(
    ("name", "container", "label"),
    [
        ("a.mp4", "mp4", None),
        ("a.MOV", "mp4", None),
        ("a.webm", "matroska", None),
        ("a.mpg", "mpegts", None),
        ("a.mp4", "mpegts", "MPEG-TS"),
        ("a.MKV", "mov", "MP4 or MOV"),
        ("a.avi", "matroska", "Matroska or WebM"),
        ("a.vob", "mpegts", "MPEG-TS"),
        ("a.ts", "wtv", "wtv"),
        ("a.mp4", None, None),
        ("a.bin", "mp4", None),
        ("a", "mp4", None),
    ],
)
def test_extension_warning(name: str, container: str | None, label: str | None) -> None:
    warning = extension_warning(Path(name), container)
    if label is None:
        assert warning is None
    else:
        extension = Path(name).suffix.lower()
        assert warning == (
            f"The extension {extension} does not match the file's container, which is {label}."
        )


def test_misnamed_files_say_what_to_rename_them_to() -> None:
    assert not MISNAMED_EXTENSIONS & VIDEO_EXTENSIONS
    assert misnamed_message(Path("a.VID"), "mov") == (
        "Not collected: the file is MP4 or MOV, saved with the wrong extension .vid. Rename it to "
        ".mp4 and add it again."
    )
    assert "is Matroska or WebM," in misnamed_message(Path("a.vid"), "matroska")
    assert "Rename it to .mkv " in misnamed_message(Path("a.vid"), "matroska")
    for unknown in (None, "bethsoftvid"):
        assert misnamed_message(Path("a.vid"), unknown) == (
            "Not collected: .vid is not a usual video extension. Rename the file to the one of its "
            "container, such as .mp4 or .mkv, and add it again."
        )


def test_every_suggested_extension_matches_its_container() -> None:
    for containers in EXTENSION_FORMATS.values():
        for container in containers - {"m4v", "mpegvideo", "live_flv", "mpegtsraw"}:
            usual = re.search(r"Rename it to (\.\w+) ", misnamed_message(Path("a.vid"), container))
            assert usual is not None and container in EXTENSION_FORMATS[usual[1]]


def test_every_collected_extension_has_its_containers() -> None:
    assert set(EXTENSION_FORMATS) == VIDEO_EXTENSIONS


@pytest.mark.ffmpeg
@pytest.mark.parametrize(
    ("extension", "muxer", "codec"),
    [
        (".mkv", "matroska", "libx264"),
        (".webm", "webm", "vorbis"),
        (".mp4", "mp4", "libx264"),
        (".m4v", "ipod", "libx264"),
        (".mov", "mov", "libx264"),
        (".3gp", "3gp", "libx264"),
        (".avi", "avi", "mpeg4"),
        (".wmv", "asf", "wmv2"),
        (".flv", "flv", "flv"),
        (".ts", "mpegts", "libx264"),
        (".m2ts", "mpegts", "libx264"),
        (".mpg", "mpeg", "mpeg2video"),
        (".mpeg", "mpeg2video", "mpeg2video"),
        (".vob", "vob", "mpeg2video"),
        (".ogv", "ogv", "flac"),
        (".rmvb", "rm", "rv20"),
    ],
)
def test_extensions_match_what_ffprobe_calls_their_containers(
    tmp_path: Path, extension: str, muxer: str, codec: str
) -> None:
    # WebM and Ogg get sound only: not every FFmpeg build can encode the video they take.
    sound = codec in ("vorbis", "flac")
    path = tmp_path / f"a{extension}"
    args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i"]
    if sound:
        args += ["sine=duration=1", "-ac", "2", "-strict", "experimental", "-c:a", codec]
    else:
        args += ["testsrc=size=176x144:rate=25:duration=1", "-pix_fmt", "yuv420p", "-c:v", codec]
    subprocess.run([*args, "-f", muxer, str(path)], check=True)
    container = inspect(path).technical.container
    assert container is not None and extension_warning(path, container) is None
    other = path.with_suffix(".avi" if extension != ".avi" else ".mkv")
    assert extension_warning(other, container) is not None


@pytest.mark.ffmpeg
def test_the_container_of_a_file_with_a_wrong_extension(tmp_path: Path) -> None:
    for container in ("mp4", "mov"):
        path = tmp_path / f"{container}.mkv"
        args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi"]
        args += ["-i", "testsrc=size=176x144:rate=25:duration=1", "-c:v", "mpeg4"]
        subprocess.run([*args, "-f", container, str(path)], check=True)
        assert inspect(path).technical.container == container
        # The same once it is renamed, so collecting it again finds no conflict.
        renamed = path.rename(path.with_suffix(f".{container}"))
        assert inspect(renamed).technical.container == container


def test_from_ffprobe_full_mapping() -> None:
    data = {
        "streams": [stream(field_order="tt", codec_name="h264")],
        "format": {"format_name": "matroska,webm", "duration": "61.5", "bit_rate": "4000000"},
    }
    result = from_ffprobe(data, Path("x.mkv"))
    tech = result.technical
    assert tech.duration_us == 61_500_000
    assert tech.container == "matroska"
    assert tech.bitrate_bps == 4_000_000
    assert tech.primary_video.scan_type == "interlaced"
    assert tech.primary_video.video_codec == "h264"


def test_unknown_values_stay_unknown() -> None:
    result = from_ffprobe({"streams": [stream(field_order="unknown")], "format": {}}, Path("x"))
    assert result.technical.primary_video.scan_type is None
    assert result.technical.duration_us is None
    assert any("Scan type" in w for w in result.warnings)
    nothing = from_ffprobe({"streams": [], "format": {}}, Path("x"))
    assert nothing.technical.primary_video.video_codec is None
    assert any("No eligible video stream" in w for w in nothing.warnings)


def frames(*flags: object) -> list[object]:
    return [{"interlaced_frame": flag} for flag in flags]


@pytest.mark.parametrize(
    ("sampled", "expected"),
    [
        (frames(1, 1, 1), "interlaced"),
        (frames(0, 0), "progressive"),
        (frames(1, 0, 1), None),
        (frames(1, None), None),
        ([{}, {}], None),
        ([], None),
    ],
)
def test_scan_type_from_frames(sampled: list[object], expected: str | None) -> None:
    assert scan_type_from_frames(sampled) == expected


def scanned(field_order: str | None, sampled: list[object] | None) -> Inspection:
    fields = {} if field_order is None else {"field_order": field_order}
    data: dict[str, Any] = {"streams": [{**stream(), "field_order": None, **fields}], "format": {}}
    return from_ffprobe(data, Path("x"), sampled)


@pytest.mark.parametrize(
    ("field_order", "sampled", "expected"),
    [
        # No declared field order: the frames decide, and must agree.
        (None, frames(1, 1), "interlaced"),
        ("unknown", frames(0, 0), "progressive"),
        ("unknown", frames(1, 0), None),
        # A declared field order the frames confirm.
        ("progressive", frames(0, 0), "progressive"),
        ("tt", frames(1, 1), "interlaced"),
        ("bt", frames(1, 0, 1), "interlaced"),  # An interlaced stream may code frames whole.
        # A declared field order the frames contradict, as a wrong container flag does.
        ("progressive", frames(1, 1), None),
        ("progressive", frames(0, 1, 0), None),
        ("tt", frames(0, 0), None),
        # Frames that cannot be judged leave the declared field order.
        ("progressive", [], "progressive"),
        ("tb", None, "interlaced"),
        ("progressive", frames(1, None), "progressive"),
        ("unknown", [], None),
        ("unknown", [{}, {}], None),
    ],
)
def test_scan_type_checks_the_declared_field_order_against_the_frames(
    field_order: str | None, sampled: list[object] | None, expected: str | None
) -> None:
    result = scanned(field_order, sampled)
    assert result.technical.primary_video.scan_type == expected
    scan_warnings = [w for w in result.warnings if w.startswith("Scan type")]
    assert len(scan_warnings) == (1 if expected is None else 0)


def test_scan_type_warnings_say_why_it_is_unknown() -> None:
    def warning(field_order: str | None, sampled: list[object] | None) -> str:
        return next(w for w in scanned(field_order, sampled).warnings if w.startswith("Scan"))

    assert "mix of interlaced and progressive" in warning(None, frames(1, 0))
    assert warning("progressive", frames(0, 1, 1)) == (
        "Scan type is unknown: the stream is declared progressive,"
        " but 2 of 3 sampled frames are interlaced."
    )
    assert warning("tt", frames(0, 0)) == (
        "Scan type is unknown: the stream is declared interlaced,"
        " but all 2 sampled frames are progressive."
    )
    assert "do not say whether" in warning(None, [{}, {}])
    assert warning(None, []) == "Scan type is unknown."


def test_frame_probe_targets_the_primary_stream() -> None:
    cover = stream(index=0, disposition={"default": 0, "attached_pic": 1})
    assert frame_probe_stream({"streams": [cover, stream(index=1, field_order="unknown")]}) == 1
    assert frame_probe_stream({"streams": [stream(index=0)]}) == 0
    assert frame_probe_stream({"streams": [stream(field_order="unknown")]}) is None  # No index.
    assert frame_probe_stream({"streams": []}) is None


@pytest.fixture
def media(tmp_path: Path) -> Path:
    """A file for ``FakeFfprobe`` to report on: the checks read its container's sizes."""
    path = tmp_path / "a.mkv"
    path.write_bytes(b"media")
    return path


class FakeFfprobe:
    def __init__(
        self,
        streams: list[dict[str, Any]],
        frames_output: object,
        fmt: dict[str, Any] | None = None,
        seekable: bool = True,
    ) -> None:
        self.streams = streams
        self.frames_output = frames_output
        self.fmt = fmt or {}
        self.seekable = seekable
        self.calls: list[list[str]] = []

    @property
    def frame_calls(self) -> list[list[str]]:
        return [c for c in self.calls if any(a.startswith("frame=") for a in c)]

    def __call__(self, args: list[str], **_: object) -> FfprobeRun:
        self.calls.append(args)
        out: object
        if "-show_streams" in args:
            out = {"streams": self.streams, "format": self.fmt}
        elif not any(a.startswith("frame=") for a in args):
            out = {"packets": list[object]()}  # The tail read for the length checks.
        elif isinstance(self.frames_output, int):
            return FfprobeRun(self.frames_output, b"", b"")
        elif not self.seekable and "," in args[args.index("-read_intervals") + 1]:
            return FfprobeRun(1, b"", b"Could not seek to position")
        else:
            out = self.frames_output
        return FfprobeRun(0, json.dumps(out).encode(), b"")


def test_frames_are_sampled_across_the_file() -> None:
    def intervals(fmt: dict[str, Any], streams: list[dict[str, Any]] | None = None) -> str:
        return frame_sample_intervals({"streams": streams or [stream()], "format": fmt})

    n = FRAME_SAMPLE_PACKETS
    assert intervals({"duration": "100.000000", "start_time": "0.000000"}) == (
        f"%+#{n},20.000000%+#{n},40.000000%+#{n},60.000000%+#{n},80.000000%+#{n}"
    )
    # ffprobe's interval times are absolute, so they count from the file's start time.
    assert intervals({"duration": "5.000000", "start_time": "1001.400000"}) == (
        f"%+#{n},1002.400000%+#{n},1003.400000%+#{n},1004.400000%+#{n},1005.400000%+#{n}"
    )
    assert intervals({"duration": "10", "start_time": "N/A"}).split(",")[1] == f"2%+#{n}"
    assert intervals({}, [stream(duration="10")]).split(",")[1] == f"2%+#{n}"
    # Without a duration there is nowhere to seek to.
    assert intervals({}) == f"%+#{n}"
    assert intervals({"duration": "0"}) == f"%+#{n}"


def test_overlapping_samples_count_each_frame_once() -> None:
    sampled: list[object] = [
        {"pts_time": "0.000000", "interlaced_frame": 0},
        {"pts_time": "0.040000", "interlaced_frame": 0},
        {"pts_time": "0.040000", "interlaced_frame": 0},
        {"pts_time": "N/A", "interlaced_frame": 1},
        {"pts_time": "N/A", "interlaced_frame": 1},
        {"interlaced_frame": 1},
    ]
    assert distinct_frames(sampled) == [sampled[0], sampled[1], *sampled[3:]]


def test_inspect_samples_frames_when_field_order_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = FakeFfprobe(
        [{"codec_type": "audio", "index": 0}, {**stream(index=1), "field_order": None}],
        {"frames": frames(1, 1, 1)},
    )
    monkeypatch.setattr(ffprobe, "_ffprobe_process", probe)
    result = inspect(Path("a.mp4"), ffprobe="ffprobe")
    assert result.technical.primary_video.scan_type == "interlaced"
    assert len(probe.calls) == 2
    sample = probe.calls[1]
    assert sample[sample.index("-select_streams") + 1] == "1"
    assert sample[sample.index("-read_intervals") + 1] == f"%+#{FRAME_SAMPLE_PACKETS}"


def test_inspect_finds_interlacing_later_in_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    sampled = [{"pts_time": f"{i}.000000", "interlaced_frame": int(i >= 60)} for i in range(80)]
    probe = FakeFfprobe(
        [stream(index=0)], {"frames": sampled}, {"duration": "100", "start_time": "0"}
    )
    monkeypatch.setattr(ffprobe, "_ffprobe_process", probe)
    result = inspect(Path("a.mkv"), ffprobe="ffprobe")
    assert result.technical.primary_video.scan_type is None
    assert "20 of 80 sampled frames are interlaced" in " ".join(result.warnings)
    (sample,) = probe.frame_calls
    assert sample[sample.index("-read_intervals") + 1].count(",") == 4


def test_a_file_that_cannot_seek_is_sampled_at_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = FakeFfprobe(
        [stream(index=0, field_order="unknown")],
        {"frames": frames(1, 1)},
        {"duration": "100"},
        seekable=False,
    )
    monkeypatch.setattr(ffprobe, "_ffprobe_process", probe)
    assert inspect(Path("a.h264"), ffprobe="ffprobe").technical.primary_video.scan_type == (
        "interlaced"
    )
    reads = [c[c.index("-read_intervals") + 1] for c in probe.frame_calls]
    assert len(reads) == 2 and "," in reads[0] and reads[1] == f"%+#{FRAME_SAMPLE_PACKETS}"


def test_ffprobe_writes_its_report_through_its_own_output(
    monkeypatch: pytest.MonkeyPatch, media: Path
) -> None:
    # Printed to standard output the default way, the end of the report waits for the C
    # runtime's flush at exit, which Windows sometimes loses on a busy computer.
    probe = FakeFfprobe([stream(index=0, duration="12")], {"frames": frames(0, 0)})
    monkeypatch.setattr(ffprobe, "_ffprobe_process", probe)
    assert inspect(media, ffprobe="ffprobe").detections is not None
    assert len(probe.calls) == 3  # Streams and format, sampled frames, the last packets.
    for call in probe.calls:
        assert call[call.index("-o") + 1] == "pipe:1"


def child(code: str) -> list[str]:
    """A Python process standing in for ffprobe."""
    return [sys.executable, "-c", f"import sys, time\n{code}"]


REPORT = json.dumps({"format": {"duration": "12.0"}})


def test_a_complete_report_is_kept_when_ffprobe_never_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On Windows ffprobe sometimes deadlocks while it exits, its report already written.
    monkeypatch.setattr(ffprobe, "FFPROBE_EXIT_GRACE_S", 0.5)
    started = time.monotonic()
    run = ffprobe._ffprobe_process(
        child(f"sys.stdout.write({REPORT!r}); sys.stdout.flush(); time.sleep(60)"), timeout=30
    )
    assert run.returncode is None
    assert json.loads(run.stdout) == json.loads(REPORT)
    assert time.monotonic() - started < 10


def test_an_unfinished_report_or_an_error_waits_for_ffprobe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ffprobe, "FFPROBE_EXIT_GRACE_S", 0.3)
    unfinished = f"sys.stdout.write({REPORT[:-1]!r}); sys.stdout.flush(); time.sleep(60)"
    # A complete report with something on stderr may come from a run that failed.
    with_error = (
        f"sys.stdout.write({REPORT!r}); sys.stdout.flush();"
        " sys.stderr.write('Invalid data'); sys.stderr.flush(); time.sleep(60)"
    )
    for code in (unfinished, with_error):
        with pytest.raises(subprocess.TimeoutExpired):
            ffprobe._ffprobe_process(child(code), timeout=2)


def test_a_finished_ffprobe_gives_its_exit_code_and_output() -> None:
    code = f"sys.stdout.write({REPORT!r}); sys.stderr.write('warn'); sys.exit(3)"
    assert ffprobe._ffprobe_process(child(code), timeout=30) == FfprobeRun(
        3, REPORT.encode(), b"warn"
    )


def test_only_damaged_content_makes_a_file_unreadable(
    monkeypatch: pytest.MonkeyPatch, media: Path
) -> None:
    def failing(stderr: bytes, returncode: int = 1) -> None:
        def run(args: list[str], timeout: float) -> FfprobeRun:
            del args, timeout
            return FfprobeRun(returncode, b"{\n\n}", stderr)

        monkeypatch.setattr(ffprobe, "_ffprobe_process", run)

    failing(b"a.mkv: Invalid data found when processing input\n")
    with pytest.raises(UnreadableFile) as damaged:
        inspect(media, ffprobe="ffprobe")
    assert [d.code for d in damaged.value.detections] == ["unreadable"]
    # A file that could not be reached, or an ffprobe that does not start, blames no file.
    for stderr, returncode in ((b"a.mkv: Input/output error\n", 1), (b"", 0xC0000135)):
        failing(stderr, returncode)
        with pytest.raises(InspectionError) as raised:
            inspect(media, ffprobe="ffprobe")
        assert not isinstance(raised.value, UnreadableFile)


def test_checks_that_could_not_finish_give_a_warning(
    monkeypatch: pytest.MonkeyPatch, media: Path
) -> None:
    probe = FakeFfprobe([stream(index=0, duration="12")], {"frames": frames(0, 0)})

    def no_tail(args: list[str], timeout: float) -> FfprobeRun:
        if any(a.startswith("packet=") for a in args):
            raise subprocess.TimeoutExpired(args, timeout)
        return probe(args)

    monkeypatch.setattr(ffprobe, "_ffprobe_process", no_tail)
    result = inspect(media, ffprobe="ffprobe")
    assert result.detections is None
    assert any("could not finish" in w for w in result.warnings)


def test_inspect_samples_frames_when_field_order_is_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = FakeFfprobe([stream(index=0)], {"frames": frames(0, 0)})
    monkeypatch.setattr(ffprobe, "_ffprobe_process", probe)
    assert inspect(Path("a.mp4"), ffprobe="ffprobe").technical.primary_video.scan_type == (
        "progressive"
    )
    assert len(probe.calls) == 2
    sample = probe.calls[1]
    assert sample[sample.index("-select_streams") + 1] == "0"


def test_inspect_distrusts_a_field_order_the_frames_contradict(
    monkeypatch: pytest.MonkeyPatch, media: Path
) -> None:
    # A Matroska FlagInterlaced or QuickTime fiel atom saying progressive over interlaced video.
    probe = FakeFfprobe([stream(index=0)], {"frames": frames(1, 1, 1)})
    monkeypatch.setattr(ffprobe, "_ffprobe_process", probe)
    result = inspect(media, ffprobe="ffprobe")
    assert result.technical.primary_video.scan_type is None
    assert any("declared progressive" in w for w in result.warnings)
    # Not mixed interlacing: that is for a stream that declares no field order.
    assert result.detections is not None
    assert "mixed_interlacing" not in [d.code for d in result.detections]


def test_mixed_frames_are_an_issue_only_without_a_declared_field_order(
    monkeypatch: pytest.MonkeyPatch, media: Path
) -> None:
    def codes(field_order: str | None) -> list[str]:
        probe = FakeFfprobe(
            [{**stream(index=0), "field_order": field_order}], {"frames": frames(1, 0, 1)}
        )
        monkeypatch.setattr(ffprobe, "_ffprobe_process", probe)
        result = inspect(media, ffprobe="ffprobe")
        assert result.detections is not None
        return [d.code for d in result.detections]

    assert "mixed_interlacing" in codes(None)
    assert "mixed_interlacing" not in codes("tt")
    assert "mixed_interlacing" not in codes("progressive")


def test_a_failed_frame_sample_keeps_the_declared_field_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = FakeFfprobe([stream(index=0, field_order="tt")], 1)
    monkeypatch.setattr(ffprobe, "_ffprobe_process", probe)
    result = inspect(Path("a.mp4"), ffprobe="ffprobe")
    assert result.technical.primary_video.scan_type == "interlaced"
    assert not any(w.startswith("Scan type") for w in result.warnings)


def test_a_failed_frame_sample_leaves_scan_type_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = FakeFfprobe([stream(index=0, field_order="unknown")], 1)
    monkeypatch.setattr(ffprobe, "_ffprobe_process", probe)
    result = inspect(Path("a.mp4"), ffprobe="ffprobe")
    assert result.technical.primary_video.scan_type is None
    assert "Scan type is unknown." in result.warnings


@pytest.mark.ffmpeg
def test_scan_type_of_real_files(tmp_path: Path) -> None:
    def encode(name: str, seconds: int, *codec: str) -> Path:
        path = tmp_path / name
        source = f"testsrc2=size=320x240:rate=25:duration={seconds}"
        args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", source]
        subprocess.run([*args, *codec, str(path)], check=True)
        return path

    # Encoded as fields, top first, from frames flagged that way (FFmpeg 9 has no -top).
    fields = ("-vf", "setfield=tff", "-flags", "+ildct+ilme")

    def scan(path: Path) -> str | None:
        return inspect(path).technical.primary_video.scan_type

    # MPEG-4 Part 2 in MP4 declares no field order, so the frames decide.
    assert scan(encode("p.mp4", 3, "-c:v", "mpeg4")) == "progressive"
    assert scan(encode("i.mp4", 3, "-c:v", "mpeg4", *fields)) == "interlaced"
    # Interlaced from 3 s of 5: past the start, which alone reads as progressive.
    encode("first.ts", 3, "-c:v", "mpeg4")
    encode("second.ts", 2, "-c:v", "mpeg4", *fields)
    late = tmp_path / "late.mp4"
    # Relative names keep a Windows drive letter out of the concat: URL.
    copy = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", "concat:first.ts|second.ts"]
    subprocess.run([*copy, "-c", "copy", late.name], check=True, cwd=tmp_path)
    result = inspect(late)
    assert result.technical.primary_video.scan_type is None
    assert result.detections is not None
    assert "mixed_interlacing" in [d.code for d in result.detections]
    # Matroska that declares interlaced video progressive: its FlagInterlaced element (ID 0x9A,
    # one byte long) turned from 1 (interlaced) to 2 (progressive). Patched by hand, since
    # whether ffmpeg writes such a file itself depends on its version.
    right = encode("right.mkv", 3, "-c:v", "mpeg4", *fields)
    assert scan(right) == "interlaced"
    data = right.read_bytes()
    header = data[: data.index(b"\x1f\x43\xb6\x75")]  # Before the first Cluster.
    assert header.count(b"\x9a\x81\x01") == 1
    wrong = tmp_path / "wrong.mkv"
    wrong.write_bytes(data.replace(b"\x9a\x81\x01", b"\x9a\x81\x02", 1))
    result = inspect(wrong)
    assert result.technical.primary_video.scan_type is None
    assert any("declared progressive" in w for w in result.warnings)
