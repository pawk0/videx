"""Identity-tag parsing: ``[vx-v42-3fa9c1d2]`` (docs/DESIGN.md "Identity tags").

A tag is a lookup hint, never proof of identity. Any bracketed group that starts with
``vx`` followed by ``-`` or ``]`` (ignoring case) is treated as an attempted Videx tag; it is
valid only in the exact lowercase form below.
"""

import re
from dataclasses import dataclass
from typing import Literal

IDENTITY_TAG_RE = re.compile(r"\[vx-v([1-9][0-9]*)-([0-9a-f]{8,64})\]")
_ATTEMPTED_TAG_RE = re.compile(r"\[vx(?:-[^\[\]]*)?\]", re.IGNORECASE)
MIN_PREFIX_LENGTH = 8

type TagParseStatus = Literal["absent", "valid", "multiple", "malformed"]


@dataclass(frozen=True, slots=True)
class IdentityTag:
    video_id: int
    hash_prefix: str
    start: int
    end: int

    @property
    def text(self) -> str:
        return format_identity_tag(self.video_id, self.hash_prefix)


@dataclass(frozen=True, slots=True)
class IdentityTagParse:
    status: TagParseStatus
    tag: IdentityTag | None
    spans: tuple[tuple[int, int], ...]


def format_identity_tag(video_id: int, hash_prefix: str) -> str:
    return f"[vx-v{video_id}-{hash_prefix}]"


def parse_identity_tag(basename: str) -> IdentityTagParse:
    """Find the single Videx identity tag in a basename, classifying ambiguity."""
    attempts = list(_ATTEMPTED_TAG_RE.finditer(basename))
    spans = tuple((m.start(), m.end()) for m in attempts)
    if not attempts:
        return IdentityTagParse("absent", None, spans)
    valid = [IDENTITY_TAG_RE.fullmatch(m.group(0)) for m in attempts]
    if any(v is None for v in valid):
        return IdentityTagParse("malformed", None, spans)
    if len(attempts) > 1:
        return IdentityTagParse("multiple", None, spans)
    match = valid[0]
    assert match is not None
    video_id = int(match.group(1))
    if video_id > 2**63 - 1:
        return IdentityTagParse("malformed", None, spans)
    attempt = attempts[0]
    tag = IdentityTag(video_id, match.group(2), attempt.start(), attempt.end())
    return IdentityTagParse("valid", tag, spans)
