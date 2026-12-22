"""The sizes a container declares, compared with the file (videx_collector.detection.structure)."""

from pathlib import Path

import pytest

from videx_collector.detection.structure import missing_bytes


def box(kind: bytes, payload: bytes = b"") -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def large_box(kind: bytes, payload: bytes) -> bytes:
    return b"\x00\x00\x00\x01" + kind + (16 + len(payload)).to_bytes(8, "big") + payload


FTYP = box(b"ftyp", b"isom" + bytes(4))
MOOV = box(b"moov", bytes(100))
EBML = b"\x1a\x45\xdf\xa3\x84" + bytes(4)
SEGMENT = b"\x18\x53\x80\x67"
VOID = b"\xec\x83" + bytes(3)


def missing(tmp_path: Path, data: bytes) -> int:
    path = tmp_path / "file"
    path.write_bytes(data)
    return missing_bytes(path)


@pytest.mark.parametrize("mdat", [box(b"mdat", bytes(1000)), large_box(b"mdat", bytes(1000))])
def test_a_media_box_past_the_end_of_the_file(tmp_path: Path, mdat: bytes) -> None:
    whole = FTYP + MOOV + mdat
    assert missing(tmp_path, whole) == 0
    assert missing(tmp_path, whole[:-300]) == 300
    # An index at the end, cut short or not reached.
    assert missing(tmp_path, FTYP + mdat + MOOV[:-40]) == 40
    # Older QuickTime files start with the media.
    assert missing(tmp_path, mdat[:-1]) == 1


def test_bytes_after_a_whole_mp4_are_not_a_cut_off_box(tmp_path: Path) -> None:
    whole = FTYP + MOOV + box(b"mdat", bytes(1000))
    for appended in (b"TAG" + b"x" * 125, bytes(64), b"\x7f\xff\xff\xffjunk", b"abc"):
        assert missing(tmp_path, whole + appended) == 0
    # A last box of size 0 runs to the end of the file, wherever that is.
    assert missing(tmp_path, FTYP + b"\x00\x00\x00\x00mdat" + bytes(50)) == 0


def test_a_matroska_segment_past_the_end_of_the_file(tmp_path: Path) -> None:
    sized = SEGMENT + b"\x01" + (1000).to_bytes(7, "big") + bytes(1000)
    assert missing(tmp_path, EBML + sized) == 0
    assert missing(tmp_path, EBML + sized[:-250]) == 250
    assert missing(tmp_path, EBML + VOID + sized[:-250]) == 250
    assert missing(tmp_path, EBML + sized + b"appended") == 0
    # A live recording leaves the size unknown, in any length.
    for unknown in (b"\xff", b"\x01" + b"\xff" * 7):
        assert missing(tmp_path, EBML + SEGMENT + unknown + bytes(10)) == 0


def test_other_or_damaged_files_say_nothing(tmp_path: Path) -> None:
    for data in (b"", b"\x1a\x45", EBML, EBML + bytes(20), EBML + b"\x18\x53", b"RIFF" + bytes(40)):
        assert missing(tmp_path, data) == 0
    # A size that no file has still fits the details of a detected issue.
    assert missing(tmp_path, FTYP + b"\x00\x00\x00\x01mdat" + b"\xff" * 8) == 2**63 - 1
