"""The sizes a file's own container declares, compared with the file (part of the probe checks,
``videx_collector.detection.probe``), and the ISO BMFF box headers the read checks also walk.

``missing_bytes`` needs no ffprobe, so it also works on a file ffprobe cannot open, such as an
MP4 cut off before the index at its end. It reads only headers:

- ISO BMFF (MP4, MOV): the boxes at the top level. The file is cut off when one that holds media
  or its index (``MEDIA_BOXES``) runs past the end of the file. Any other type there may be bytes
  appended to a whole file that only look like a box, so it says nothing.
- Matroska and WebM: the ``Segment`` element, which holds everything after the EBML header. A
  live recording leaves its size unknown, which says nothing.

A file cut exactly between two boxes, and any other container, is not seen here.
"""

import os
import struct
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO, NamedTuple

from videx_contracts.common import INT64_MAX

MEDIA_BOXES = frozenset({b"mdat", b"moov", b"moof"})
# The types an ISO BMFF file starts with; older QuickTime files have no ``ftyp``.
FIRST_BOXES = MEDIA_BOXES | {b"ftyp", b"styp", b"free", b"skip", b"wide", b"pnot"}
EBML_ID = b"\x1a\x45\xdf\xa3"
SEGMENT_ID = b"\x18\x53\x80\x67"
# Elements looked at before giving up on finding the Segment: it follows the EBML header, with
# at most some padding between.
MAX_LEADING_ELEMENTS = 8


class Box(NamedTuple):
    kind: bytes
    offset: int
    header: int
    size: int  # With the header, as declared: it can run past the end of the file.


def _box_at(handle: BinaryIO, pos: int, end: int) -> Box | None:
    """The box whose header is at ``pos``; None at the end or when the header is damaged."""
    if pos + 8 > end:
        return None
    _ = handle.seek(pos)
    head = handle.read(16)
    if len(head) < 8:
        return None
    size, kind = struct.unpack_from(">I4s", head)
    header = 8
    if size == 1:
        if len(head) < 16:
            return None
        size, header = struct.unpack_from(">Q", head, 8)[0], 16
    elif size == 0:
        size = end - pos
    return None if size < header else Box(kind, pos, header, size)


def boxes(handle: BinaryIO, start: int, end: int) -> Iterator[Box]:
    """The ISO BMFF boxes between two file offsets; stops at the first damaged header, or box
    that runs past ``end``."""
    pos = start
    while (box := _box_at(handle, pos, end)) is not None and pos + box.size <= end:
        yield box
        pos += box.size


def missing_bytes(path: Path) -> int:
    """How many bytes the file is shorter than its container declares; 0 when it is whole, or
    when the container does not say. Raises ``OSError`` when the file cannot be read."""
    with path.open("rb") as handle:
        end = handle.seek(0, os.SEEK_END)
        _ = handle.seek(0)
        head = handle.read(8)
        if head[:4] == EBML_ID:
            declared = _segment_end(handle, end)
        elif head[4:] in FIRST_BOXES:
            declared = _boxes_end(handle, end)
        else:
            return 0
    return min(max(0, declared - end), INT64_MAX)


def _boxes_end(handle: BinaryIO, end: int) -> int:
    """Where the last top-level box ends, when it holds media; else ``end``."""
    pos = 0
    for box in boxes(handle, 0, end):
        pos = box.offset + box.size
    last = _box_at(handle, pos, end)
    return pos + last.size if last is not None and last.kind in MEDIA_BOXES else end


def _segment_end(handle: BinaryIO, end: int) -> int:
    """Where the Matroska Segment ends, or ``end`` when it is not found or declares no size."""
    pos = 0
    for _ in range(MAX_LEADING_ELEMENTS):
        _ = handle.seek(pos)
        head = handle.read(12)
        id_length = _vint_length(head)
        size_length = _vint_length(head[id_length:])
        if not id_length or id_length > 4 or not size_length or id_length + size_length > len(head):
            return end
        header = id_length + size_length
        mask = (1 << 7 * size_length) - 1
        size = int.from_bytes(head[id_length:header], "big") & mask
        if size == mask:  # All ones: unknown.
            return end
        pos += header + size
        if head[:id_length] == SEGMENT_ID:
            return pos
    return end


def _vint_length(data: bytes) -> int:
    """The length of the EBML variable-size integer ``data`` starts with; 0 when it is none."""
    return 9 - data[0].bit_length() if data and data[0] else 0
