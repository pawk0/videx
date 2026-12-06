"""Possible matches for an unidentified file: hints for the person assigning it, never proof.

A video is scored by its best name similarity (its title, or a name one of its files had) plus a
duration bonus. Names are normalized first: tags, release labels, copy suffixes, accents,
apostrophes and case go; episode and part markers get one spelling. Different sequence numbers
(part 1 and part 2, 2019 and 2020) cut the similarity hard, so neighbours rank below the match.
"""

import re
import unicodedata
from dataclasses import dataclass

from rapidfuzz import fuzz

THRESHOLD = 0.6
NAME_FLOOR = 0.5  # Duration supports a name match but never makes one.
NUMBER_CONFLICT = 0.4
DURATION_BONUS = 0.2

_TAGS = re.compile(r"\[[^\[\]]*\]")
_COPY = re.compile(r"(?:\s*-\s*copy|\s*\(\d{1,2}\))+\s*$", re.IGNORECASE)
_DOTTED = re.compile(r"\b(?:[hx]\.26[45]|(?:ddp?|aac)?[257]\.[01])\b", re.IGNORECASE)
_APOSTROPHES = re.compile("['`\u00b4\u02b9\u02bb\u02bc\u02bd\u2018\u2019\u201b\u2032]")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")
_EPISODE = re.compile(r"\bs(\d{1,3})e(\d{1,4})\b|\b(\d{1,2})x(\d{1,3})\b")
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9}
_MARKERS = {"pt": "part", "part": "part", "vol": "vol", "volume": "vol", "ep": "ep"}
_NOISE = frozenset(  # A word list reads best as words.
    "4k 8k uhd fhd hd sd hdr hdr10 dv sdr 8bit 10bit 12bit x264 x265 h264 h265 hevc avc av1"  # noqa: SIM905
    " vp9 xvid divx mpeg2 web dl webdl webrip bluray bdrip brrip dvdrip hdtv hdrip remux aac"
    " ac3 eac3 dts ddp dd flac mp3 opus atmos 360p 480p 576p 720p 1080p 1440p 2160p 1080i"
    " 480i 576i mkv mp4 avi mov webm proper repack".split()
)


@dataclass(frozen=True, slots=True)
class Name:
    words: tuple[str, ...]
    numbers: tuple[int, ...]  # Episode, part, year and other sequence numbers, in order.

    @property
    def text(self) -> str:
        return " ".join(self.words)


def normalize(name: str) -> Name:
    stem = name.rsplit(".", 1)[0] if re.search(r"\.[A-Za-z0-9]{2,4}$", name) else name
    stem = _COPY.sub("", _TAGS.sub(" ", stem))
    stem = _CAMEL.sub(" ", _DOTTED.sub(" ", _APOSTROPHES.sub("", stem)))
    plain = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode().lower()
    plain = _EPISODE.sub(lambda m: f" s{int(m[1] or m[3])} e{int(m[2] or m[4])} ", plain)
    words: list[str] = []
    numbers: list[int] = []
    previous = ""
    for raw in re.findall(r"[a-z0-9]+", plain):
        if raw in _NOISE:
            continue
        roman = previous in ("part", "vol") and raw in _ROMAN  # Part II is part 2.
        word = str(_ROMAN[raw]) if roman else _MARKERS.get(raw, raw)
        if match := re.fullmatch(r"[se]?(\d+)", word):
            numbers.append(int(match[1]))
        words.append(word)
        previous = word
    return Name(tuple(words), tuple(numbers))


def similarity(a: Name, b: Name) -> float:
    """0 to 1. Words in any order, typos, and joined compounds (Spider-Man, Spiderman) match."""
    if not a.words or not b.words:
        return 0.0
    spaced = (fuzz.token_set_ratio(a.text, b.text) + fuzz.token_sort_ratio(a.text, b.text)) / 2
    joined = fuzz.ratio("".join(a.words), "".join(b.words))
    score = max(spaced, joined) / 100
    if a.numbers and b.numbers and a.numbers != b.numbers:
        score *= NUMBER_CONFLICT
    return score


def duration_bonus(duration_us: int | None, others: list[int]) -> float:
    """+0.2 within 2 s or 2%; -0.2 when one is less than half the other; 0 otherwise."""
    if duration_us is None or not others:
        return 0.0
    closest = min(others, key=lambda d: abs(d - duration_us))
    if abs(closest - duration_us) <= max(2_000_000, 0.02 * max(closest, duration_us)):
        return DURATION_BONUS
    return -DURATION_BONUS if min(closest, duration_us) * 2 < max(closest, duration_us) else 0.0


@dataclass(frozen=True, slots=True)
class Candidate:
    video_id: int
    names: list[Name]
    durations: list[int]


@dataclass(frozen=True, slots=True)
class Match:
    video_id: int
    score: float
    same_duration: bool


def suggest(
    names: list[Name], duration_us: int | None, candidates: list[Candidate], limit: int = 10
) -> list[Match]:
    """The candidates worth showing for a file with ``names``, best first."""
    matches: list[Match] = []
    for candidate in candidates:
        name = max((similarity(a, b) for a in names for b in candidate.names), default=0.0)
        if name < NAME_FLOOR:
            continue
        bonus = duration_bonus(duration_us, candidate.durations)
        if name + bonus >= THRESHOLD:
            matches.append(Match(candidate.video_id, min(1.0, name + bonus), bonus > 0))
    matches.sort(key=lambda m: (-m.score, m.video_id))
    return matches[:limit]
