"""Versioned naming configuration: the resolution table (docs/DESIGN.md "Resolution and
codec labels"). Its digest participates in rename-preview validation."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from videx_server.receipts.canonical import canonical_json


@dataclass(frozen=True, slots=True)
class ResolutionBucket:
    tag: str
    sizes: tuple[tuple[int, int], ...]
    # The 16:9 entry eligible for the cropped-widescreen shortcut, if any.
    widescreen: tuple[int, int] | None
    # The tag for interlaced footage in this bucket (``1080i`` for ``1080p``); None gives
    # interlaced footage no resolution tag.
    interlaced_tag: str | None = None

    @property
    def tags(self) -> tuple[str, ...]:
        return (self.tag,) if self.interlaced_tag is None else (self.tag, self.interlaced_tag)


@dataclass(frozen=True, slots=True)
class NamingConfig:
    version: int
    tolerance: float
    resolutions: tuple[ResolutionBucket, ...]

    @property
    def digest(self) -> str:
        data = {
            "version": self.version,
            "tolerance_ppm": round(self.tolerance * 1_000_000),
            "resolutions": [
                {
                    "tag": b.tag,
                    "sizes": [list(s) for s in b.sizes],
                    "widescreen": list(b.widescreen) if b.widescreen else None,
                    "interlaced_tag": b.interlaced_tag,
                }
                for b in self.resolutions
            ],
        }
        return hashlib.sha256(canonical_json(data)).hexdigest()


DEFAULT_NAMING = NamingConfig(
    version=2,
    tolerance=0.02,
    resolutions=(
        ResolutionBucket("360p", ((640, 360),), (640, 360), "360i"),
        # The last two sizes of 480p and 576p: 720-wide NTSC at the ITU pixel aspect ratios
        # (40:33, 10:11), and 720-wide PAL at the ITU (16:11, 12:11) or DV ratios. They keep
        # the padding columns around the 704-wide picture.
        ResolutionBucket(
            "480p", ((854, 480), (640, 480), (873, 480), (655, 480)), (854, 480), "480i"
        ),
        ResolutionBucket(
            "576p", ((1024, 576), (768, 576), (1048, 576), (786, 576)), (1024, 576), "576i"
        ),
        ResolutionBucket("720p", ((1280, 720), (960, 720)), (1280, 720), "720i"),
        ResolutionBucket("1080p", ((1920, 1080), (1440, 1080)), (1920, 1080), "1080i"),
        ResolutionBucket("1440p", ((2560, 1440),), (2560, 1440), "1440i"),
        ResolutionBucket("2160p", ((3840, 2160),), (3840, 2160), "2160i"),
    ),
)


def default_interlaced_tag(tag: str) -> str | None:
    """``1080p`` → ``1080i``; tags not ending in ``p`` get no interlaced form by default."""
    if tag[-1:] == "p":
        return tag[:-1] + "i"
    if tag[-1:] == "P":
        return tag[:-1] + "I"
    return None


def _tag(value: object, where: str) -> str:
    if not isinstance(value, str) or not value or "[" in value or "]" in value:
        raise ValueError(f"{where} must be a nonempty tag without brackets")
    return value


def _pair(value: object, where: str) -> tuple[int, int]:
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a [width, height] pair of positive integers")
    items = cast(list[object], value)
    if len(items) != 2:
        raise ValueError(f"{where} must be a [width, height] pair of positive integers")
    width, height = items
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError(f"{where} must be a [width, height] pair of positive integers")
    return (width, height)


def load_naming_config(path: Path) -> NamingConfig:
    """Load ``{"version", "tolerance", "resolutions": [{"tag", "sizes", "widescreen",
    "interlaced_tag"}]}``. A missing ``interlaced_tag`` is derived from ``tag`` (``1080p`` →
    ``1080i``); ``null`` gives interlaced footage no tag in that bucket."""
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("naming configuration must be a JSON object")
    config = cast(dict[str, object], raw)
    version = config.get("version")
    tolerance = config.get("tolerance", 0.02)
    entries = config.get("resolutions")
    if type(version) is not int or version < 1:
        raise ValueError("naming configuration needs a positive integer version")
    if not isinstance(tolerance, int | float) or not 0 <= tolerance < 0.5:
        raise ValueError("tolerance must be a number in [0, 0.5)")
    if not isinstance(entries, list) or not entries:
        raise ValueError("resolutions must be a nonempty list")
    buckets: list[ResolutionBucket] = []
    for index, entry in enumerate(cast(list[object], entries)):
        where = f"resolutions[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object")
        fields = cast(dict[str, object], entry)
        tag = _tag(fields.get("tag"), f"{where}.tag")
        sizes = fields.get("sizes")
        wide = fields.get("widescreen")
        if "interlaced_tag" not in fields:
            interlaced = default_interlaced_tag(tag)
        elif fields["interlaced_tag"] is None:
            interlaced = None
        else:
            interlaced = _tag(fields["interlaced_tag"], f"{where}.interlaced_tag")
        if not isinstance(sizes, list) or not sizes:
            raise ValueError(f"{where}.sizes must be a nonempty list")
        pairs = tuple(_pair(size, f"{where}.sizes") for size in cast(list[object], sizes))
        widescreen = None if wide is None else _pair(wide, f"{where}.widescreen")
        buckets.append(ResolutionBucket(tag, pairs, widescreen, interlaced))
    # A tag must name one scan type, or existing tags could not be told apart.
    progressive = {b.tag.lower() for b in buckets}
    for bucket in buckets:
        if bucket.interlaced_tag is not None and bucket.interlaced_tag.lower() in progressive:
            raise ValueError(f"interlaced tag {bucket.interlaced_tag!r} is also a resolution tag")
    return NamingConfig(version, float(tolerance), tuple(buckets))
