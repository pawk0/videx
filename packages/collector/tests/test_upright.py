import subprocess
from pathlib import Path

import pytest

from videx_collector import upright as module
from videx_collector.inspection.ffprobe import InspectionError
from videx_collector.upright import quarter_turn, upright

ARGV = ["video-compare", "a", "b"]
PLAIN: dict[str, object] = {
    "codec_type": "video",
    "sample_aspect_ratio": "1:1",
    "field_order": "progressive",
    "color_space": "bt709",
    "color_range": "tv",
    "r_frame_rate": "25/1",
}


def turned(angle: int, **fields: object) -> dict[str, object]:
    return PLAIN | fields | {"side_data_list": [{"rotation": angle}]}


def filters_for(
    monkeypatch: pytest.MonkeyPatch, left: dict[str, object] | None, right: dict[str, object]
) -> tuple[str, str] | None:
    """The filters for two files with these video streams; None for one that cannot be read."""
    streams = {"a": left, "b": right}

    def run(_ffprobe: str, args: list[str], _timeout: float) -> object:
        stream = streams[args[-1]]
        if stream is None:
            raise InspectionError
        return {"streams": [stream]}

    monkeypatch.setattr(module, "run_ffprobe", run)
    return upright(ARGV, "ffprobe", Path("a"), Path("b"))


@pytest.mark.parametrize(
    ("angle", "clockwise"),
    # ffprobe gives the angle counterclockwise, without decimals.
    [(0, 0), (-90, 90), (90, 270), (180, 180), (-180, 180), (-17, 0), (45, 0), (-89, 90), (1, 0)],
)
def test_only_quarter_turns_are_followed(angle: int, clockwise: int) -> None:
    assert quarter_turn(turned(angle)) == clockwise


def test_the_viewer_keeps_its_own_filters_unless_they_tilt(monkeypatch: pytest.MonkeyPatch) -> None:
    assert filters_for(monkeypatch, PLAIN, turned(90)) is None
    assert filters_for(monkeypatch, None, turned(-17)) is None
    assert filters_for(monkeypatch, turned(-17), PLAIN) == ("", "")


def matrix(*rows: str) -> dict[str, object]:
    """A stream with this display matrix, as ffprobe prints it, whose angle it gives as 0."""
    lines = "".join(f"\n{i:08}: {row}" for i, row in enumerate(rows)) + "\n"
    return PLAIN | {"side_data_list": [{"displaymatrix": lines, "rotation": 0}]}


@pytest.mark.parametrize(
    ("stream", "tilts"),
    [
        (matrix("0 0 0", "0 0 0", "0 0 1073741824"), True),
        (matrix("65536 0 0", "0 0 0", "0 0 1073741824"), True),
        (matrix("65536 0 0", "0 65536 0", "0 0 1073741824"), False),
        (matrix("0 65536 0", "-65536 0 0", "0 0 1073741824"), False),
        (matrix("something else"), False),
    ],
)
def test_a_matrix_without_an_angle_tilts(
    monkeypatch: pytest.MonkeyPatch, stream: dict[str, object], tilts: bool
) -> None:
    assert filters_for(monkeypatch, PLAIN, stream) == (("", "") if tilts else None)


@pytest.mark.parametrize(
    ("other", "expected"),
    [
        (turned(-90), ("", "transpose=clock")),
        (turned(180), ("", "hflip,vflip")),
        (PLAIN | {"sample_aspect_ratio": "64:45"}, ("", "scale=iw*sar:ih")),
        (PLAIN | {"sample_aspect_ratio": "8:9"}, ("", "scale=iw:ih/sar")),
        (PLAIN | {"sample_aspect_ratio": "0:1"}, ("", "")),
        (PLAIN | {"r_frame_rate": "60000/1001"}, ("fps=60000/1001", "")),
        (PLAIN | {"r_frame_rate": "24000/1001"}, ("", "fps=25/1")),
        (PLAIN | {"r_frame_rate": "0/0"}, ("", "fps=25/1")),
        # Deinterlacing gives a frame per field.
        (PLAIN | {"field_order": "tt"}, ("fps=50/1", "bwdif")),
        (PLAIN | {"color_space": "unknown"}, ("", "setparams=colorspace=bt709")),
        (
            {"codec_type": "video", "r_frame_rate": "25/1"},
            ("", "setparams=colorspace=bt709:range=tv"),
        ),
    ],
)
def test_the_other_automatic_filters_are_kept(
    monkeypatch: pytest.MonkeyPatch, other: dict[str, object], expected: tuple[str, str]
) -> None:
    assert filters_for(monkeypatch, turned(-17), other) == expected


@pytest.mark.parametrize(
    "argv",
    [["mpv", "a", "b"], ["video-compare", "-l", "yadif", "a"], ["video-compare", "-o", "my.opt"]],
)
def test_other_viewers_and_configured_filters_are_left_alone(argv: list[str]) -> None:
    assert upright(argv, "no-ffprobe", Path("a"), Path("b")) is None


@pytest.mark.ffmpeg
def test_an_angle_is_read_from_a_file(tmp_path: Path) -> None:
    plain, tilted = tmp_path / "plain.mp4", tmp_path / "tilted.mp4"
    color = ["-f", "lavfi", "-i", "color=red:s=64x36:r=25:d=1", "-pix_fmt", "yuv420p", str(plain)]
    copy = ["-display_rotation", "-18", "-i", str(plain), "-c", "copy", str(tilted)]
    ffmpeg = ["ffmpeg", "-v", "error"]
    for arguments in (color, copy):
        _ = subprocess.run([*ffmpeg, *arguments], check=True)
    assert upright(ARGV, "ffprobe", plain, plain) is None
    assert upright(ARGV, "ffprobe", tilted, plain) is not None

    # The matrix is in the track's header, here one that changes nothing; now without its scales.
    data = bytearray(plain.read_bytes())
    start = data.index(b"tkhd") + 44
    assert data[start : start + 4] == b"\0\1\0\0"
    data[start : start + 32] = bytes(32)
    zeros = tmp_path / "zeros.mp4"
    _ = zeros.write_bytes(data)
    assert upright(ARGV, "ffprobe", plain, zeros) is not None
