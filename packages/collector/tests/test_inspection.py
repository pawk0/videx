import json
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from videx_collector import inspection
from videx_collector.inspection import (
    FRAME_SAMPLE_PACKETS,
    Inspection,
    container_name,
    display_dimensions,
    frame_probe_stream,
    from_ffprobe,
    inspect,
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


class FakeFfprobe:
    def __init__(self, streams: list[dict[str, Any]], frames_output: object) -> None:
        self.streams = streams
        self.frames_output = frames_output
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(args)
        out: object
        if "-show_streams" in args:
            out = {"streams": self.streams, "format": dict[str, Any]()}
        elif isinstance(self.frames_output, int):
            return subprocess.CompletedProcess(args, self.frames_output, b"", b"")
        else:
            out = self.frames_output
        return subprocess.CompletedProcess(args, 0, json.dumps(out).encode(), b"")


def test_inspect_samples_frames_when_field_order_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = FakeFfprobe(
        [{"codec_type": "audio", "index": 0}, {**stream(index=1), "field_order": None}],
        {"frames": frames(1, 1, 1)},
    )
    monkeypatch.setattr(inspection.subprocess, "run", probe)
    result = inspect(Path("a.mp4"), ffprobe="ffprobe")
    assert result.technical.primary_video.scan_type == "interlaced"
    assert len(probe.calls) == 2
    sample = probe.calls[1]
    assert sample[sample.index("-select_streams") + 1] == "1"
    assert sample[sample.index("-read_intervals") + 1] == f"%+#{FRAME_SAMPLE_PACKETS}"


def test_inspect_samples_frames_when_field_order_is_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = FakeFfprobe([stream(index=0)], {"frames": frames(0, 0)})
    monkeypatch.setattr(inspection.subprocess, "run", probe)
    assert inspect(Path("a.mp4"), ffprobe="ffprobe").technical.primary_video.scan_type == (
        "progressive"
    )
    assert len(probe.calls) == 2
    sample = probe.calls[1]
    assert sample[sample.index("-select_streams") + 1] == "0"


def test_inspect_distrusts_a_field_order_the_frames_contradict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A Matroska FlagInterlaced or QuickTime fiel atom saying progressive over interlaced video.
    probe = FakeFfprobe([stream(index=0)], {"frames": frames(1, 1, 1)})
    monkeypatch.setattr(inspection.subprocess, "run", probe)
    result = inspect(Path("a.mkv"), ffprobe="ffprobe")
    assert result.technical.primary_video.scan_type is None
    assert any("declared progressive" in w for w in result.warnings)
    # Not mixed interlacing: that is for a stream that declares no field order.
    assert result.detections is not None
    assert "mixed_interlacing" not in [d.code for d in result.detections]


def test_mixed_frames_are_an_issue_only_without_a_declared_field_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def codes(field_order: str | None) -> list[str]:
        probe = FakeFfprobe(
            [{**stream(index=0), "field_order": field_order}], {"frames": frames(1, 0, 1)}
        )
        monkeypatch.setattr(inspection.subprocess, "run", probe)
        result = inspect(Path("a.mp4"), ffprobe="ffprobe")
        assert result.detections is not None
        return [d.code for d in result.detections]

    assert "mixed_interlacing" in codes(None)
    assert "mixed_interlacing" not in codes("tt")
    assert "mixed_interlacing" not in codes("progressive")


def test_a_failed_frame_sample_keeps_the_declared_field_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = FakeFfprobe([stream(index=0, field_order="tt")], 1)
    monkeypatch.setattr(inspection.subprocess, "run", probe)
    result = inspect(Path("a.mp4"), ffprobe="ffprobe")
    assert result.technical.primary_video.scan_type == "interlaced"
    assert not any(w.startswith("Scan type") for w in result.warnings)


def test_a_failed_frame_sample_leaves_scan_type_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = FakeFfprobe([stream(index=0, field_order="unknown")], 1)
    monkeypatch.setattr(inspection.subprocess, "run", probe)
    result = inspect(Path("a.mp4"), ffprobe="ffprobe")
    assert result.technical.primary_video.scan_type is None
    assert "Scan type is unknown." in result.warnings
