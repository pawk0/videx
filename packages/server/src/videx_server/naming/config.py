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
                }
                for b in self.resolutions
            ],
        }
        return hashlib.sha256(canonical_json(data)).hexdigest()


DEFAULT_NAMING = NamingConfig(
    version=1,
    tolerance=0.02,
    resolutions=(
        ResolutionBucket("360p", ((640, 360),), (640, 360)),
        ResolutionBucket("480p", ((854, 480), (640, 480)), (854, 480)),
        ResolutionBucket("720p", ((1280, 720), (960, 720)), (1280, 720)),
        ResolutionBucket("1080p", ((1920, 1080), (1440, 1080)), (1920, 1080)),
        ResolutionBucket("1440p", ((2560, 1440),), (2560, 1440)),
        ResolutionBucket("2160p", ((3840, 2160),), (3840, 2160)),
    ),
)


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
    """Load ``{"version", "tolerance", "resolutions": [{"tag", "sizes", "widescreen"}]}``."""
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
        tag = fields.get("tag")
        sizes = fields.get("sizes")
        wide = fields.get("widescreen")
        if not isinstance(tag, str) or not tag or "[" in tag or "]" in tag:
            raise ValueError(f"{where}.tag must be a nonempty tag without brackets")
        if not isinstance(sizes, list) or not sizes:
            raise ValueError(f"{where}.sizes must be a nonempty list")
        pairs = tuple(_pair(size, f"{where}.sizes") for size in cast(list[object], sizes))
        widescreen = None if wide is None else _pair(wide, f"{where}.widescreen")
        buckets.append(ResolutionBucket(tag, pairs, widescreen))
    return NamingConfig(version, float(tolerance), tuple(buckets))
