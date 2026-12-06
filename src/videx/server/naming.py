"""Proposed filenames with identity and quality tags (docs/DESIGN.md "Renaming").

The descriptive name is kept. A recognized tag is corrected in place when the catalog shows it
is wrong, kept with a warning when that cannot be told, and appended when missing and known.
Appended tags sit together after one space; the identity tag always comes last.
"""

import re
from dataclasses import dataclass, field
from typing import Literal

from videx.tags import IdentityTag, format_tag, parse_tag
from videx.wire import RenameBlocked, RenamePlan, RenameReady, RenameUnchanged

type Category = Literal["resolution", "codec", "vertical", "clip"]
CATEGORIES: tuple[Category, ...] = ("resolution", "codec", "vertical", "clip")
TOLERANCE = 0.02


@dataclass(frozen=True, slots=True)
class Bucket:
    tag: str
    interlaced: str
    sizes: tuple[tuple[int, int], ...]  # The first is the widescreen size (see ``buckets``).


# 480 and 576 also hold 720-wide NTSC/PAL at the broadcast pixel aspect ratios, which keep the
# padding columns around the 704-wide picture.
RESOLUTIONS = (
    Bucket("360p", "360i", ((640, 360),)),
    Bucket("480p", "480i", ((854, 480), (640, 480), (873, 480), (655, 480))),
    Bucket("576p", "576i", ((1024, 576), (768, 576), (1048, 576), (786, 576))),
    Bucket("720p", "720i", ((1280, 720), (960, 720))),
    Bucket("1080p", "1080i", ((1920, 1080), (1440, 1080))),
    Bucket("1440p", "1440i", ((2560, 1440),)),
    Bucket("2160p", "2160i", ((3840, 2160),)),
)
CODEC_TAGS = {"av1": "AV1", "h264": "x264", "hevc": "x265", "vp9": "VP9"}
# Existing labels recognized as codec tags (any case), and the codec each one means.
CODEC_LABELS = {
    "av1": "av1",
    "x264": "h264",
    "h264": "h264",
    "h.264": "h264",
    "avc": "h264",
    "x265": "hevc",
    "h265": "hevc",
    "h.265": "hevc",
    "hevc": "hevc",
    "vp9": "vp9",
}
_RESOLUTION_LABELS = {t.lower() for b in RESOLUTIONS for t in (b.tag, b.interlaced)}
_BRACKETS = re.compile(r"\[([^\[\]]*)\]")


@dataclass(frozen=True, slots=True)
class Want:
    """The tag a category should have; ``None`` means it should have none."""

    tag: str | None


@dataclass(frozen=True, slots=True)
class Unsure:
    reason: str


@dataclass(frozen=True, slots=True)
class Facts:
    video_id: int
    full_hash: str
    prefix_length: int  # Shortest hash prefix no other catalog file shares (at least 8).
    width: int | None
    height: int | None
    scan_type: str | None
    video_codec: str | None
    clip_classification: str


@dataclass(frozen=True, slots=True)
class Found:
    category: Category
    text: str
    start: int
    end: int


def split_extension(filename: str) -> tuple[str, str]:
    dot = filename.rfind(".")
    return (filename, "") if dot <= 0 else (filename[:dot], filename[dot:])


def buckets(width: int, height: int) -> list[Bucket]:
    """Buckets within 2% per side, either way round. A widescreen size also takes cropped
    footage: a matching long side with a shorter short side (1920x800 is 1080p)."""
    long, short = max(width, height), min(width, height)

    def near(value: int, standard: int) -> bool:
        return abs(value - standard) <= TOLERANCE * standard

    return [
        b
        for b in RESOLUTIONS
        if any(near(long, w) and near(short, h) for w, h in b.sizes)
        or (near(long, b.sizes[0][0]) and short < b.sizes[0][1])
    ]


def _resolution(facts: Facts) -> Want | Unsure:
    if facts.width is None or facts.height is None or facts.scan_type is None:
        return Unsure("dimensions or scan type unknown")
    found = buckets(facts.width, facts.height)
    if len(found) > 1:
        return Unsure("dimensions match several resolutions")
    if not found:
        return Want(None)
    return Want(found[0].interlaced if facts.scan_type == "interlaced" else found[0].tag)


def expected(facts: Facts) -> dict[Category, Want | Unsure]:
    dims = facts.width is not None and facts.height is not None
    tall = dims and (facts.height or 0) > (facts.width or 0)
    clip: Want | Unsure = {
        "clip": Want("clip"),
        "not_clip": Want(None),
    }.get(facts.clip_classification, Unsure("clip classification unknown"))
    return {
        "resolution": _resolution(facts),
        "codec": Unsure("codec unknown")
        if facts.video_codec is None
        else Want(CODEC_TAGS.get(facts.video_codec)),
        "vertical": Want("vertical" if tall else None) if dims else Unsure("dimensions unknown"),
        "clip": clip,
    }


def _category(text: str) -> Category | None:
    lower = text.lower()
    if lower in _RESOLUTION_LABELS:
        return "resolution"
    if lower in CODEC_LABELS:
        return "codec"
    return "vertical" if lower == "vertical" else "clip" if lower == "clip" else None


def _same(existing: str, wanted: str) -> bool:
    lower, target = existing.lower(), wanted.lower()
    return lower == target or CODEC_LABELS.get(lower, lower) == CODEC_LABELS.get(target, target)


def _remove(stem: str, start: int, end: int) -> str:
    """Cut ``stem[start:end]`` and one of the spaces it leaves doubled or dangling."""
    before, after = stem[:start], stem[end:]
    if before.endswith(" ") and (after.startswith(" ") or not after):
        before = before[:-1]
    elif not before and after.startswith(" "):
        after = after[1:]
    return before + after


def _edits(found: list[Found], want: Want) -> tuple[list[tuple[int, int, str]], str]:
    """In-place edits (start, end, replacement) and a tag to append, for one category."""
    if want.tag is None:
        return [(f.start, f.end, "") for f in found], ""
    if not found:
        return [], f"[{want.tag}]"
    keeper = next((f for f in found if _same(f.text, want.tag)), None)
    edits = [(f.start, f.end, "") for f in found if f is not (keeper or found[0])]
    if keeper is None:
        edits.append((found[0].start, found[0].end, f"[{want.tag}]"))
    return edits, ""


def _apply(stem: str, edits: list[tuple[int, int, str]], suffix: str) -> str:
    for start, end, replacement in sorted(edits, reverse=True):
        stem = stem[:start] + replacement + stem[end:] if replacement else _remove(stem, start, end)
    if not suffix:
        return stem
    base = stem.rstrip(" ")
    return base + suffix if not base or base.endswith("]") else f"{base} {suffix}"


def _identity(tag: IdentityTag | None, stem: str, facts: Facts) -> tuple[str, bool]:
    """The identity tag to write, and whether it replaces the old one in place (a tag in the
    middle of the name) rather than being appended (no tag, or one already at the end)."""
    prefix = facts.full_hash[: facts.prefix_length]
    if tag is not None and facts.full_hash.startswith(tag.hash_prefix):
        prefix = max(prefix, tag.hash_prefix, key=len)  # Keep a longer valid prefix.
    in_place = tag is not None and stem[tag.end :].strip() != ""
    return format_tag(facts.video_id, prefix), in_place


@dataclass(slots=True)
class _Changes:
    edits: list[tuple[int, int, str]] = field(default_factory=list[tuple[int, int, str]])
    suffix: str = ""
    warnings: list[str] = field(default_factory=list[str])
    reasons: list[str] = field(default_factory=list[str])


def _tag_changes(stem: str, facts: Facts) -> _Changes:
    """Edits bringing the resolution, codec and clip tags in ``stem`` in line with ``facts``."""
    found = [
        Found(category, m.group(1), m.start(), m.end())
        for m in _BRACKETS.finditer(stem)
        if (category := _category(m.group(1))) is not None
    ]
    changes = _Changes()
    for category, want in expected(facts).items():
        mine = [f for f in found if f.category == category]
        if isinstance(want, Unsure):
            if len({_category_key(f.text) for f in mine}) > 1:
                changes.reasons.append(f"Conflicting {category} tags; {want.reason}.")
            elif mine:
                changes.warnings.append(f"Kept [{mine[0].text}]: {want.reason}.")
            continue
        more, appended = _edits(mine, want)
        changes.edits += more
        changes.suffix += appended
    if facts.video_codec is None or facts.width is None:
        changes.warnings.append(
            "Technical metadata is incomplete; only the tags it shows are added."
        )
    return changes


def propose(filename: str, facts: Facts) -> RenamePlan:
    stem, extension = split_extension(filename)
    tag = parse_tag(stem)
    if tag == "malformed":
        return RenameBlocked(reasons=["The name has a malformed or second Videx tag."])
    changes = _tag_changes(stem, facts)
    if changes.reasons:
        return RenameBlocked(reasons=changes.reasons)
    old = None if tag == "absent" else tag
    identity, in_place = _identity(old, stem, facts)
    if old is not None:
        end = old.end if in_place else len(stem)
        changes.edits.append((old.start, end, identity if in_place else ""))
        if format_tag(old.video_id, old.hash_prefix) != identity:
            changes.warnings.append(f"Replaces the stale tag {stem[old.start : old.end]}.")
    new = _apply(stem, changes.edits, changes.suffix + ("" if in_place else identity)) + extension
    if new == filename:
        return RenameUnchanged(warnings=changes.warnings)
    return RenameReady(new_filename=new, warnings=changes.warnings)


def _category_key(text: str) -> str:
    lower = text.lower()
    return CODEC_LABELS.get(lower, lower)
