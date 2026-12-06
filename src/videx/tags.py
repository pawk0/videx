"""Identity tags such as ``[vx-v42-3fa9c1d2]`` (docs/DESIGN.md "Identity tags").

A tag names a video number and the start of the file's BLAKE3 hash. It is a lookup hint, never
proof. Any bracketed group starting with ``vx`` (any case) counts as an attempted tag; only the
exact lowercase form below is valid.
"""

import re
from dataclasses import dataclass
from typing import Literal

from videx.wire import TagStatus

_VALID = re.compile(r"\[vx-v([1-9][0-9]{0,17})-([0-9a-f]{8,64})\]")
_ATTEMPT = re.compile(r"\[vx(?:-[^\[\]]*)?\]", re.IGNORECASE)
PREFIX_LENGTH = 8


@dataclass(frozen=True, slots=True)
class IdentityTag:
    video_id: int
    hash_prefix: str
    start: int
    end: int


type TagParse = IdentityTag | Literal["absent", "malformed"]


def format_tag(video_id: int, hash_prefix: str) -> str:
    return f"[vx-v{video_id}-{hash_prefix}]"


def parse_tag(name: str) -> TagParse:
    """The one valid tag in ``name``; ``malformed`` covers a broken tag and several tags."""
    attempts = list(_ATTEMPT.finditer(name))
    if not attempts:
        return "absent"
    match = _VALID.fullmatch(attempts[0].group(0))
    if len(attempts) > 1 or match is None:
        return "malformed"
    return IdentityTag(int(match.group(1)), match.group(2), attempts[0].start(), attempts[0].end())


def tag_status(name: str, video_id: int | None, full_hash: str | None) -> TagStatus:
    """What the tag in ``name`` says about a file of ``video_id`` with ``full_hash``."""
    match parse_tag(name):
        case "absent" | "malformed" as status:
            return status
        case IdentityTag(video_id=tagged, hash_prefix=prefix):
            if full_hash is None or not full_hash.startswith(prefix):
                return "conflicting"
            return "consistent" if tagged == video_id else "stale"
