"""Rename proposals (docs/DESIGN.md "Renaming").

The descriptive name is preserved. Recognized tags are corrected in place when metadata or
explicit classification establishes they are wrong, preserved with a warning when that
cannot be determined, and appended when missing and determinable. New tags are appended
adjacent to each other after one space, with the identity tag last before the extension.
"""

import re
from dataclasses import dataclass, field
from typing import Literal

from videx_contracts.tags import format_identity_tag, parse_identity_tag
from videx_server.naming.config import NamingConfig

type Category = Literal["resolution", "codec", "vertical", "clip"]

CODEC_TAGS: dict[str, str] = {"av1": "AV1", "h264": "x264", "hevc": "x265", "vp9": "VP9"}
# Recognized existing labels (compared case-insensitively) and the codec they denote.
CODEC_EQUIVALENTS: dict[str, str] = {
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
APPEND_ORDER: tuple[Category, ...] = ("resolution", "codec", "vertical", "clip")
_BRACKET_RE = re.compile(r"\[([^\[\]]*)\]")


@dataclass(frozen=True, slots=True)
class NamingInput:
    filename: str
    video_id: int
    full_hash: str
    min_prefix_length: int
    width: int | None
    height: int | None
    scan_type: str | None
    video_codec: str | None
    clip_classification: str


@dataclass
class Issue:
    code: str
    message: str


@dataclass
class TagChange:
    kind: str
    before: str | None
    after: str | None


@dataclass
class NamingResult:
    new_filename: str | None
    tag_changes: list[TagChange] = field(default_factory=list[TagChange])
    blockers: list[Issue] = field(default_factory=list[Issue])
    warnings: list[Issue] = field(default_factory=list[Issue])


@dataclass(frozen=True, slots=True)
class Expectation:
    """``known`` False: cannot be determined; otherwise ``tag`` is the wanted tag or None."""

    known: bool
    tag: str | None
    reason: str = ""


@dataclass
class _Found:
    category: Category
    text: str  # bracket content
    start: int
    end: int


def split_extension(filename: str) -> tuple[str, str]:
    dot = filename.rfind(".")
    if dot <= 0:
        return filename, ""
    return filename[:dot], filename[dot:]


def resolution_bucket(config: NamingConfig, width: int, height: int) -> set[str]:
    long_side, short_side = max(width, height), min(width, height)
    tol = config.tolerance
    matches: set[str] = set()
    for bucket in config.resolutions:
        for std_long, std_short in bucket.sizes:
            if (
                abs(long_side - std_long) <= tol * std_long
                and abs(short_side - std_short) <= tol * std_short
            ):
                matches.add(bucket.tag)
        if bucket.widescreen is not None:
            wl, ws = bucket.widescreen
            if abs(long_side - wl) <= tol * wl and short_side < ws:
                matches.add(bucket.tag)
    return matches


def expectations(config: NamingConfig, data: NamingInput) -> dict[Category, Expectation]:
    out: dict[Category, Expectation] = {}
    dims = data.width is not None and data.height is not None
    if not dims or data.scan_type is None:
        out["resolution"] = Expectation(False, None, "dimensions or scan type unknown")
    else:
        assert data.width is not None and data.height is not None
        buckets = resolution_bucket(config, data.width, data.height)
        if len(buckets) == 1:
            bucket = next(b for b in config.resolutions if b.tag in buckets)
            if data.scan_type == "interlaced":
                out["resolution"] = Expectation(
                    True, bucket.interlaced_tag, "no interlaced tag for this resolution"
                )
            else:
                out["resolution"] = Expectation(True, bucket.tag)
        elif buckets:
            out["resolution"] = Expectation(False, None, "dimensions match several buckets")
        else:
            out["resolution"] = Expectation(True, None, "no resolution bucket fits")

    if data.video_codec is None:
        out["codec"] = Expectation(False, None, "codec unknown")
    else:
        out["codec"] = Expectation(True, CODEC_TAGS.get(data.video_codec))

    if not dims:
        out["vertical"] = Expectation(False, None, "dimensions unknown")
    else:
        assert data.width is not None and data.height is not None
        out["vertical"] = Expectation(True, "vertical" if data.height > data.width else None)

    if data.clip_classification == "clip":
        out["clip"] = Expectation(True, "clip")
    elif data.clip_classification == "not_clip":
        out["clip"] = Expectation(True, None)
    else:
        out["clip"] = Expectation(False, None, "clip classification unknown")
    return out


def _categorize(content: str, config: NamingConfig) -> Category | None:
    lower = content.lower()
    if any(lower == tag.lower() for b in config.resolutions for tag in b.tags):
        return "resolution"
    if lower in CODEC_EQUIVALENTS:
        return "codec"
    if lower == "vertical":
        return "vertical"
    if lower == "clip":
        return "clip"
    return None


def _same_tag(category: Category, existing: str, wanted: str) -> bool:
    if category == "codec":
        return CODEC_EQUIVALENTS.get(existing.lower()) == CODEC_EQUIVALENTS.get(wanted.lower())
    return existing.lower() == wanted.lower()


def _remove_span(stem: str, start: int, end: int) -> str:
    before, after = stem[:start], stem[end:]
    if before.endswith(" ") and (after.startswith(" ") or after == ""):
        before = before[:-1]
    elif before == "" and after.startswith(" "):
        after = after[1:]
    return before + after


def propose(config: NamingConfig, data: NamingInput) -> NamingResult:  # noqa: C901
    result = NamingResult(new_filename=None)
    stem, extension = split_extension(data.filename)

    identity = parse_identity_tag(stem)
    if identity.status == "multiple":
        result.blockers.append(
            Issue("identity_tag_ambiguous", "Several Videx identity tags are present.")
        )
    elif identity.status == "malformed":
        result.blockers.append(
            Issue("identity_tag_malformed", "A malformed Videx identity tag is present.")
        )

    found: list[_Found] = []
    for match in _BRACKET_RE.finditer(stem):
        if any(s <= match.start() < e for s, e in identity.spans):
            continue
        category = _categorize(match.group(1), config)
        if category is not None:
            found.append(_Found(category, match.group(1), match.start(), match.end()))

    wanted = expectations(config, data)
    # (start, end, replacement) edits on the stem; replacement "" removes the tag.
    edits: list[tuple[int, int, str]] = []
    appended: dict[Category, str] = {}
    for category in APPEND_ORDER:
        expectation = wanted[category]
        tags = [f for f in found if f.category == category]
        distinct = {
            t.text.lower() if category != "codec" else CODEC_EQUIVALENTS[t.text.lower()]
            for t in tags
        }
        if not expectation.known:
            if len(distinct) > 1:
                result.blockers.append(
                    Issue(
                        "descriptive_tag_conflict",
                        f"Conflicting {category} tags cannot be resolved: {expectation.reason}.",
                    )
                )
            elif tags:
                result.warnings.append(
                    Issue(
                        "uncertain_tag_preserved",
                        f"Kept [{tags[0].text}] because its correctness cannot be determined "
                        f"({expectation.reason}).",
                    )
                )
            continue
        target = expectation.tag
        if target is None:
            for tag in tags:
                edits.append((tag.start, tag.end, ""))
                result.tag_changes.append(TagChange(category, f"[{tag.text}]", None))
            continue
        keeper = next((t for t in tags if _same_tag(category, t.text, target)), None)
        if keeper is None and tags:
            first = tags[0]
            edits.append((first.start, first.end, f"[{target}]"))
            result.tag_changes.append(TagChange(category, f"[{first.text}]", f"[{target}]"))
            keeper = first
        for tag in tags:
            if tag is not keeper:
                edits.append((tag.start, tag.end, ""))
                result.tag_changes.append(TagChange(category, f"[{tag.text}]", None))
        if not tags:
            appended[category] = f"[{target}]"
            result.tag_changes.append(TagChange(category, None, f"[{target}]"))

    if result.blockers:
        return result

    if data.scan_type is None and (data.width is not None):
        result.warnings.append(
            Issue("scan_type_unknown", "Scan type is unknown; no resolution tag is generated.")
        )
    if data.video_codec is None or data.width is None:
        result.warnings.append(
            Issue(
                "metadata_missing",
                "Some technical metadata is missing; only determinable tags are applied.",
            )
        )

    # Identity tag: keep a valid longer prefix; otherwise use the shortest unique prefix.
    prefix_length = max(8, data.min_prefix_length)
    new_identity: str
    identity_span: tuple[int, int] | None = None
    if identity.tag is not None:
        tag = identity.tag
        identity_span = (tag.start, tag.end)
        prefix = tag.hash_prefix
        if not (data.full_hash.startswith(prefix) and len(prefix) >= prefix_length):
            prefix = data.full_hash[:prefix_length]
        new_identity = format_identity_tag(data.video_id, prefix)
        if new_identity != tag.text:
            result.warnings.append(
                Issue("identity_tag_stale", f"Replacing stale identity tag {tag.text}.")
            )
            result.tag_changes.append(TagChange("identity", tag.text, new_identity))
    else:
        new_identity = format_identity_tag(data.video_id, data.full_hash[:prefix_length])
        result.tag_changes.append(TagChange("identity", None, new_identity))

    new_stem = stem
    identity_at_end = identity_span is not None and stem[identity_span[1] :].strip() == ""
    all_edits = list(edits)
    if identity_span is not None and not identity_at_end:
        all_edits.append((identity_span[0], identity_span[1], new_identity))
    elif identity_span is not None:
        all_edits.append((identity_span[0], len(stem), ""))
    for start, end, replacement in sorted(all_edits, reverse=True):
        if replacement:
            new_stem = new_stem[:start] + replacement + new_stem[end:]
        else:
            new_stem = _remove_span(new_stem, start, end)

    suffix = "".join(appended[c] for c in APPEND_ORDER if c in appended)
    if identity_span is None or identity_at_end:
        suffix += new_identity
    if suffix:
        base = new_stem.rstrip(" ")
        if base == "":
            new_stem = suffix
        elif base.endswith("]"):
            new_stem = base + suffix
        else:
            new_stem = base + " " + suffix
    result.new_filename = new_stem + extension
    return result
