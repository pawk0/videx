"""Possible matches for a catalog file not assigned to a video, shown on its page in the browser
(docs/DESIGN.md "Identification workflow"). The API's identification does not include them.

Suggestions are hints for manual review, never proof: nothing here assigns, merges, or links
records. A candidate is a video (compared through its title and its files' encountered names
and durations) or a provisional file record.

Scoring, one combined score compared with ``THRESHOLD``:

- Name, 0 to 1: the best similarity between any of the file's names and the candidate's
  title or names. Names are normalized first: bracketed tags, release labels such as ``1080p``
  or ``x264``, copy suffixes, accents, apostrophes, and case are removed, CamelCase is split,
  and episode and part markers get one spelling (``1x03`` and ``S01E03``; ``Pt 2`` and
  ``Part II``). Dashes and other punctuation separate words. A word joined by a hyphen or
  apostrophe is compared both split and joined, so ``Spider-Man`` matches ``Spider Man`` and
  ``Spiderman``.
  Phrases listed as ignored (see ``naming/ignored.py``) are left out, so that text a website adds
  to every filename does not make its files look alike.
  A full date gets one spelling too (``2024-05-12``, ``20240512``, ``12 May 2024``; see
  ``naming/dates.py``), also as a bracketed tag of its own. One that can be read in several ways,
  such as ``05.12.2024``, is compared in each of them.
  Similarity blends a character ratio (the better of in-order and sorted words) with a word
  overlap in which words rare in the catalog count more and longer words may differ by a typo.
  Conflicting episode, part, or other sequence numbers or dates cut it by more than half;
  conflicting years reduce it, and so, slightly, do dates that are only the same when one is read
  day first and the other month first. Without video stream or fingerprint evidence a candidate
  needs ``NAME_FLOOR`` on names alone, so duration supports a name match but never makes one.
- Duration, -0.2 to +0.2: full bonus within 2 seconds or 2 percent, fading to nothing at three
  times that tolerance; a penalty when one duration is less than half the other. Durations equal
  to the millisecond (the precision the file page shows) are named a match rather than similar:
  separate encodes rarely agree that closely, so it often means the same stream. It scores the
  same as any other duration within tolerance.
- Video stream: +0.8 when one of the video's files has a primary video stream of exactly the same
  size in bytes, the same codec, and a duration within tolerance (an unknown codec or duration
  does not rule it out). A remux, or a copy with other audio or subtitles, keeps the stream, so
  this suggests a video on its own, whatever the names. MPEG-TS packs H.264 and HEVC
  differently, so a remux to or from it does not match; nor does any re-encode or cut. Codecs
  with a fixed frame size, such as DV, give unrelated files of equal length the same size.
- Provisional records: +1.0 for the same full hash, +0.6 for the same byte size. A known hash or
  size that contradicts the file's fingerprint halves the score; such a record is still listed
  when its other evidence passes the threshold, so a mistaken manual entry can be found and
  corrected.

Resolution and codec are not compared otherwise: another encode of the same video often
differs in them, and unrelated videos often share them.

The index loads the whole catalog, so it is kept until the catalog changes (``IndexCache``): going
through unidentified files one by one without assigning them loads it once. Normalized names are
remembered between loads (``name_forms``), since normalizing is most of the work of a load.
"""

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from threading import Lock
from typing import Any, Literal

from rapidfuzz import fuzz, process
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from videx_server.db.models import (
    File,
    FileFilename,
    FileVideoStream,
    IgnoredPhrase,
    OperationReceipt,
    Video,
)
from videx_server.naming.dates import Reading, find_date
from videx_server.naming.engine import split_extension
from videx_server.naming.ignored import CAMEL_RE, fold, ignored_pattern

THRESHOLD = 0.6
# Without video stream or fingerprint evidence, names must be at least this similar:
# duration supports a name match but never makes one. A component this similar is also named.
NAME_FLOOR = 0.5
CHARACTER_SHARE = 0.35
TYPO_MIN_LENGTH = 4
TYPO_SIMILARITY = 85
# Normalized names remembered between index loads, at 1 to 2 KB each. Every load goes through all
# names in the catalog, so a catalog with more names than this gains almost nothing.
NAME_CACHE_SIZE = 131_072

DURATION_BONUS = 0.2
# Durations this close, or within this share of the longer one, count as the same video's.
DURATION_TOLERANCE_US = 2_000_000
DURATION_TOLERANCE_SHARE = 0.02
DURATION_PENALTY = -0.2
STREAM_BONUS = 0.8
HASH_BONUS = 1.0
SIZE_BONUS = 0.6
SEQUENCE_CONFLICT = 0.45
YEAR_CONFLICT = 0.6
# Two ambiguous dates that agree only when their parts are in different orders: names in one
# catalog mostly keep to one order, so 05.12.2024 and 12.05.2024 are more likely two days.
DATE_ORDER_CONFLICT = 0.8
FINGERPRINT_CONFLICT = 0.5

type Kind = Literal["video", "provisional_file"]
type Reason = Literal[
    "filename_similarity",
    "title_similarity",
    "video_stream_match",
    "duration_match",
    "duration_similarity",
    "duration_mismatch",
    "partial_hash_match",
    "size_match",
    "fingerprint_conflict",
]


@dataclass(frozen=True, slots=True)
class Suggestion:
    """A possible match, best first; ``score`` (0 to 1) is a hint's strength, not proof."""

    kind: Kind
    id: int
    score: float
    reasons: list[Reason]


# ---------------------------------------------------------------- name normalization

_TAG_RE = re.compile(r"\[[^\[\]]*\]")
_COPY_SUFFIX_RE = re.compile(r"(?:\s*-\s*copy|\s*\(\d{1,2}\))+\s*$", re.IGNORECASE)
# Labels written with a dot, removed before dots become word separators: h.264, 5.1, DDP5.1.
_DOTTED_NOISE_RE = re.compile(
    r"(?<![^\W_])(?:[hx]\.26[45]|(?:ddp?|aac)?[257]\.[01])(?![^\W_])", re.IGNORECASE
)
# A hyphen or apostrophe between two letters joins a compound: "Spider-Man", "Rock'n'Roll".
_JOINER_RE = re.compile(r"(?<=[^\W\d_])['\u2010\u2011-](?=[^\W\d_])")
_TOKEN_RE = re.compile(r"[^\W_]+")

# Release labels that say nothing about the content: resolution, codec, source, audio, container.
_NOISE_WORDS = frozenset(
    {
        "4k",
        "8k",
        "uhd",
        "fhd",
        "hd",
        "sd",
        "hdr",
        "hdr10",
        "dv",
        "sdr",
        "8bit",
        "10bit",
        "12bit",
        "x264",
        "x265",
        "h264",
        "h265",
        "hevc",
        "avc",
        "av1",
        "vp9",
        "xvid",
        "divx",
        "mpeg2",
        "web",
        "dl",
        "webdl",
        "webrip",
        "bluray",
        "bdrip",
        "brrip",
        "dvdrip",
        "hdtv",
        "hdrip",
        "remux",
        "rip",
        "aac",
        "ac3",
        "eac3",
        "dts",
        "ddp",
        "mp3",
        "opus",
        "flac",
        "mp4",
        "mkv",
        "avi",
        "mov",
        "webm",
        "wmv",
        "m4v",
        "ts",
        "final",
        "copy",
    }
)
_NOISE_RE = re.compile(r"\d{3,4}[pi]|\d{3,4}x\d{3,4}|\d{2,3}fps")

_EPISODE_RE = re.compile(r"s(\d{1,2})e(\d{1,3})|(\d{1,2})x(\d{1,3})|(?:ep?|episode)(\d{1,3})")
_EPISODE_WORDS = frozenset({"e", "ep", "episode"})
# Part words and their canonical spelling, so "Pt 2" and "Part II" compare equal.
_PART_WORDS = {
    "part": "part",
    "pt": "part",
    "cd": "cd",
    "disc": "disc",
    "disk": "disc",
    "vol": "vol",
    "volume": "vol",
    "chapter": "chapter",
    "ch": "chapter",
}
_PART_RE = re.compile(rf"({'|'.join(_PART_WORDS)})(\d{{1,3}})")
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9}
_DATE_MARK = "datemark"  # Stands for the date found in a name until its words are read.
_YEAR_RE = re.compile(r"(?:19|20)\d\d")


@dataclass(frozen=True, slots=True)
class Name:
    """A normalized name: comparable words plus the sequence markers found in them."""

    text: str
    tokens: frozenset[str]
    episode: tuple[int | None, int] | None = None
    part: int | None = None
    year: int | None = None
    day: date | None = None
    day_order: str | None = None  # How the date was read, when there are several ways.
    numbers: frozenset[int] = frozenset()
    loose: tuple[str, ...] = ()  # Words long enough to match despite a typo.

    @classmethod
    def of(cls, tokens: list[str], **markers: Any) -> Name:
        unique = frozenset(tokens)
        loose = tuple(t for t in unique if _loose_words(t))
        return cls(" ".join(tokens), unique, loose=loose, **markers)


def _loose_words(token: str) -> tuple[str, ...]:
    """The token itself when it is long enough to match another word despite a typo."""
    if len(token) >= TYPO_MIN_LENGTH and not any(c.isdigit() for c in token):
        return (token,)
    return ()


@lru_cache(maxsize=NAME_CACHE_SIZE)
def name_forms(
    name: str, *, has_extension: bool = True, ignored: re.Pattern[str] | None = None
) -> tuple[Name, ...]:
    """A name normalized for comparison, in one or more forms.

    Words joined by a hyphen or apostrophe give two forms, with the parts separate and joined
    ("spider man", "spiderman"; "don t", "dont"), so that either spelling elsewhere matches.
    A date that can be read in several ways gives each form once for every way.
    ``ignored`` matches the phrases to leave out (``ignored_pattern``).
    Callers compare every form and keep the best. The result depends only on the arguments, so a
    remembered one never goes stale.
    """
    stem = split_extension(name)[0] if has_extension else name
    stem = _TAG_RE.sub(_tag_date, fold(stem))
    if ignored is not None:  # Before its numbers can be read as part of a date.
        stem = ignored.sub(" ", stem)
    stem = _COPY_SUFFIX_RE.sub("", stem)
    readings: tuple[Reading | None, ...] = (None,)
    if found := find_date(stem):  # Before "5.1.2024" loses its "5.1" as an audio label.
        readings = found.readings
        stem = f"{stem[: found.start]} {_DATE_MARK} {stem[found.end :]}"
    stem = CAMEL_RE.sub(" ", _DOTTED_NOISE_RE.sub(" ", stem))
    variants = [stem]
    if _JOINER_RE.search(stem):
        variants = [_JOINER_RE.sub(" ", stem), _JOINER_RE.sub("", stem)]
    forms: dict[str, Name] = {}
    for reading in readings:
        for variant in variants:
            form = _normalize_stem(variant, reading)
            forms.setdefault(form.text, form)
    return tuple(f for f in forms.values() if f.text) or tuple(forms.values())[:1]


def normalize(name: str, *, has_extension: bool = True) -> Name:
    """The first form of ``name_forms``: any compound's parts kept separate, and a date read in
    the likeliest way."""
    return name_forms(name, has_extension=has_extension)[0]


def _tag_date(tag: re.Match[str]) -> str:
    """What a bracketed tag leaves in the name: nothing, unless it is a date."""
    content = tag[0][1:-1].strip()
    found = find_date(content)
    return f" {content} " if found and found.end - found.start == len(content) else " "


def _normalize_stem(stem: str, reading: Reading | None) -> Name:
    raw: list[str] = _TOKEN_RE.findall(stem.casefold().replace("'", ""))

    tokens: list[str] = []
    episode: tuple[int | None, int] | None = None
    part: int | None = None
    year: int | None = None
    numbers: set[int] = set()
    previous = ""
    for token in raw:
        if reading is not None and token == _DATE_MARK:
            year = reading.day.year
            tokens += [str(year), f"{reading.day:%m-%d}"]  # The year alone matches "Talk 2024".
        elif token in _NOISE_WORDS or _NOISE_RE.fullmatch(token):
            previous = ""
            continue
        elif m := _EPISODE_RE.fullmatch(token):
            season, number = (m[1], m[2]) if m[1] else (m[3], m[4]) if m[3] else (None, m[5])
            episode = (None if season is None else int(season), int(number))
            tokens += [f"s{episode[0]}", f"e{episode[1]}"] if season else [f"e{episode[1]}"]
        elif token.isdecimal() and previous in _EPISODE_WORDS:
            tokens.pop()  # "Ep 3" becomes "e3", like "E03".
            episode = (None, int(token))
            tokens.append(f"e{episode[1]}")
        elif m := _PART_RE.fullmatch(token):
            part = int(m[2])
            tokens += [_PART_WORDS[m[1]], str(part)]
        elif previous in _PART_WORDS and (token.isdecimal() or token in _ROMAN):
            part = int(token) if token.isdecimal() else _ROMAN[token]
            tokens.append(str(part))
        elif _YEAR_RE.fullmatch(token):
            year = int(token)
            tokens.append(token)
        elif token.isdecimal():
            numbers.add(int(token))
            tokens.append(str(int(token)))
        else:
            tokens.append(_PART_WORDS.get(token, token))
        previous = token
    return Name.of(
        tokens,
        episode=episode,
        part=part,
        year=year,
        day=reading and reading.day,
        day_order=reading and reading.order,
        numbers=frozenset(numbers),
    )


def _conflict(a: Name, b: Name) -> float:
    """Multiplier below 1 when both names carry different sequence numbers, dates, or years."""
    if a.episode is not None and b.episode is not None:
        seasons_differ = None not in (a.episode[0], b.episode[0]) and a.episode[0] != b.episode[0]
        if seasons_differ or a.episode[1] != b.episode[1]:
            return SEQUENCE_CONFLICT
    if a.part is not None and b.part is not None and a.part != b.part:
        return SEQUENCE_CONFLICT
    if a.numbers and b.numbers and a.numbers != b.numbers:
        return SEQUENCE_CONFLICT
    if a.day is not None and b.day is not None:
        if a.day != b.day:
            return SEQUENCE_CONFLICT
        same_order = None in (a.day_order, b.day_order) or a.day_order == b.day_order
        return 1.0 if same_order else DATE_ORDER_CONFLICT
    if a.year is not None and b.year is not None and a.year != b.year:
        return YEAR_CONFLICT
    return 1.0


class Weights:
    """Inverse document frequency of words over every name in the catalog."""

    def __init__(self, documents: list[frozenset[str]]) -> None:
        self._count = len(documents)
        self._frequency = Counter(token for doc in documents for token in doc)
        self._cache: dict[str, float] = {}

    def __call__(self, token: str) -> float:
        weight = self._cache.get(token)
        if weight is None:
            weight = math.log((self._count + 1) / (self._frequency[token] + 1)) + 1.0
            self._cache[token] = weight
        return weight

    def total(self, tokens: frozenset[str]) -> float:
        return sum(self(t) for t in tokens)


type NearWords = Mapping[str, Mapping[str, float]]


def near_words(words: Iterable[str], others: Sequence[str]) -> NearWords:
    """For each word that matches a different one on the other side despite a typo, those it
    matches and how similar they are, from either side. Both sides hold only words long enough
    for that (``Name.loose``).

    Found once for all the names to compare, since comparing words is most of the work of
    comparing names."""
    near: dict[str, dict[str, float]] = defaultdict(dict)
    for word in set(words):
        for other, ratio, _ in process.extract(  # pyrefly: ignore[no-matching-overload]
            word, others, scorer=fuzz.ratio, score_cutoff=TYPO_SIMILARITY, limit=None
        ):
            if other != word:
                near[word][other] = near[other][word] = ratio / 100
    return dict(near)


def _matched_weight(a: Name, b: Name, weights: Weights, near: NearWords) -> float:
    """Weight of a's words found in b, exactly or, for longer words, with a small typo."""
    total = 0.0
    for token in a.tokens:
        if token in b.tokens:
            total += weights(token)
        elif similar := near.get(token):
            total += weights(token) * max((similar.get(t, 0.0) for t in b.loose), default=0.0)
    return total


def word_overlap(a: Name, b: Name, weights: Weights, near: NearWords) -> float:
    """Weighted overlap of two names' words: shared words count by how rare they are."""
    shared = (_matched_weight(a, b, weights, near) + _matched_weight(b, a, weights, near)) / 2
    if not shared:
        return 0.0
    size_a, size_b = weights.total(a.tokens), weights.total(b.tokens)
    jaccard = shared / (size_a + size_b - shared)
    if min(len(a.tokens), len(b.tokens)) < 2:
        return jaccard  # One word contained in a longer name says little.
    return (jaccard + shared / min(size_a, size_b)) / 2


def name_similarity(a: Name, b: Name, weights: Weights, near: NearWords) -> float:
    """0 to 1. Names sharing no word, even allowing a typo, are not similar at all. ``near``
    holds the ``near_words`` of both names."""
    words = word_overlap(a, b, weights, near)
    if not words:
        return 0.0
    # Characters catch spelling variants the words miss; words carry most of the weight so
    # that a shared common word ("vlog") cannot make two names look alike on its own.
    chars = max(fuzz.ratio(a.text, b.text), fuzz.token_sort_ratio(a.text, b.text)) / 100
    blended = CHARACTER_SHARE * chars + (1 - CHARACTER_SHARE) * words
    return blended * _conflict(a, b)


# ---------------------------------------------------------------- other signals


def _duration_component(a: int, b: int) -> float:
    longer = max(a, b)
    difference = abs(a - b)
    tolerance = max(DURATION_TOLERANCE_US, DURATION_TOLERANCE_SHARE * longer)
    if difference <= tolerance:
        return DURATION_BONUS
    if difference <= 3 * tolerance:
        return DURATION_BONUS * (3 * tolerance - difference) / (2 * tolerance)
    if min(a, b) < 0.5 * longer:
        return DURATION_PENALTY
    return 0.0


def same_duration(duration_us: int | None, others: list[int]) -> bool:
    """Whether any of the candidate's known durations equals this one to the millisecond."""
    if duration_us is None:
        return False
    return any(duration_us // 1000 == d // 1000 for d in others)


def duration_score(duration_us: int | None, others: list[int]) -> float:
    """The best duration evidence against any of the candidate's known durations."""
    if duration_us is None or not others:
        return 0.0
    return max(_duration_component(duration_us, d) for d in others)


@dataclass(frozen=True, slots=True)
class VideoStream:
    """The measured primary video stream of one file."""

    byte_size: int
    codec: str | None = None
    duration_us: int | None = None

    def same_encode(self, other: VideoStream) -> bool:
        """Whether both are probably the same encoded stream, as in a remux. The video list makes
        the same test in SQL (``browse.SAME_STREAM_COUNT``)."""
        if self.byte_size != other.byte_size:
            return False
        if self.codec and other.codec and self.codec.lower() != other.codec.lower():
            return False
        if self.duration_us is None or other.duration_us is None:
            return True
        return _duration_component(self.duration_us, other.duration_us) == DURATION_BONUS


# ---------------------------------------------------------------- index


@dataclass(slots=True)
class Candidate:
    kind: Kind
    id: int
    titles: set[Name] = field(default_factory=set)  # All forms, deduplicated.
    names: set[Name] = field(default_factory=set)
    documents: list[frozenset[str]] = field(default_factory=list)  # Words of each distinct name.
    durations: list[int] = field(default_factory=list)
    streams: list[VideoStream] = field(default_factory=list)
    hash_algorithm: str | None = None
    full_hash: str | None = None
    byte_size: int | None = None

    def all_names(self) -> list[Name]:
        return [*self.names, *self.titles]

    def add_title(self, forms: tuple[Name, ...]) -> None:
        self._add(self.titles, forms)

    def add_name(self, forms: tuple[Name, ...]) -> None:
        self._add(self.names, forms)

    def _add(self, target: set[Name], forms: tuple[Name, ...]) -> None:
        new = [f for f in forms if f.text and f not in target]
        if not new:
            return
        target.update(new)
        self.documents.append(frozenset().union(*(f.tokens for f in new)))

    def add_duration(self, duration_us: int | None) -> None:
        if duration_us is not None:
            self.durations.append(duration_us)


@dataclass(frozen=True, slots=True)
class Query:
    """What is known about the file being identified."""

    filenames: list[str]
    duration_us: int | None = None
    stream: VideoStream | None = None
    hash_algorithm: str | None = None
    full_hash: str | None = None
    byte_size: int | None = None
    exclude_video_id: int | None = None  # Already the file's video.
    exclude_file_id: int | None = None  # The file itself.


@dataclass(frozen=True, slots=True)
class Scored:
    rank: float  # Unbounded: a hash match outranks the best name match.
    kind: Kind
    id: int
    reasons: list[Reason]

    def suggestion(self) -> Suggestion:
        score = round(min(max(self.rank, 0.0), 1.0), 3)
        return Suggestion(self.kind, self.id, score, self.reasons)


def _fingerprint(query: Query, candidate: Candidate) -> tuple[Reason | None, float, bool]:
    """Compare a provisional file's hash and size: the match reason, its bonus, and any conflict.

    A matching hash outranks a matching size; a differing hash or size is a conflict.
    """
    match: Reason | None = None
    bonus = 0.0
    conflict = False
    comparable = None in (query.hash_algorithm, candidate.hash_algorithm) or (
        query.hash_algorithm == candidate.hash_algorithm
    )
    if query.full_hash is not None and candidate.full_hash is not None and comparable:
        if query.full_hash == candidate.full_hash:
            match, bonus = "partial_hash_match", HASH_BONUS
        else:
            conflict = True
    if query.byte_size is not None and candidate.byte_size is not None:
        if query.byte_size != candidate.byte_size:
            conflict = True
        elif match is None:
            match, bonus = "size_match", SIZE_BONUS
    return match, bonus, conflict


class Index:
    """Every candidate, normalized once; reuse it to score many files.

    A word index narrows the work: a video can only be suggested when one of its names shares
    a word with the file (``name_similarity`` is 0 otherwise) or one of its files has a video
    stream of the same size, so only those videos are scored.
    Provisional records are always scored, since a hash or size can match on its own.
    """

    def __init__(self, candidates: list[Candidate], ignored: re.Pattern[str] | None = None) -> None:
        self.candidates = candidates
        self._ignored = ignored  # Left out of the candidates' names already.
        self._postings: dict[str, set[int]] = defaultdict(set)
        self._by_stream_size: dict[int, set[int]] = defaultdict(set)
        for position, candidate in enumerate(candidates):
            for stream in candidate.streams:
                self._by_stream_size[stream.byte_size].add(position)
            for name in candidate.all_names():
                for token in name.tokens:
                    self._postings[token].add(position)
        self._loose = [t for t in self._postings if _loose_words(t)]
        self._always = {i for i, c in enumerate(candidates) if c.kind == "provisional_file"}
        self.weights = Weights([d for c in candidates for d in c.documents])

    def _related(
        self, names: list[Name], stream: VideoStream | None, near: NearWords
    ) -> list[Candidate]:
        positions = set(self._always)
        if stream is not None:
            positions |= self._by_stream_size.get(stream.byte_size, set())
        for token in {t for n in names for t in n.tokens}:
            for word in (token, *near.get(token, ())):
                positions |= self._postings.get(word, set())
        return [self.candidates[i] for i in sorted(positions)]

    def suggest(self, query: Query, limit: int = 20) -> list[Suggestion]:
        forms = (
            form
            for filename in query.filenames
            for form in name_forms(filename, ignored=self._ignored)
        )
        names = list({n for n in forms if n.text})
        near = near_words((t for n in names for t in n.loose), self._loose)
        related = self._related(names, query.stream, near)
        scored = [s for c in related if (s := self._score(query, names, c, near))]
        scored.sort(key=lambda s: (-s.rank, s.id))
        return [s.suggestion() for s in scored[:limit]]

    def _best(self, names: list[Name], others: Iterable[Name], near: NearWords) -> float:
        return max(
            (name_similarity(a, b, self.weights, near) for a in names for b in others),
            default=0.0,
        )

    def _score(
        self, query: Query, names: list[Name], candidate: Candidate, near: NearWords
    ) -> Scored | None:
        if candidate.kind == "video" and candidate.id == query.exclude_video_id:
            return None
        if candidate.kind == "provisional_file" and candidate.id == query.exclude_file_id:
            return None
        reasons: list[Reason] = []
        title = self._best(names, candidate.titles, near)
        filename = self._best(names, candidate.names, near)
        if title >= NAME_FLOOR:
            reasons.append("title_similarity")
        if filename >= NAME_FLOOR:
            reasons.append("filename_similarity")
        rank = max(title, filename)

        stream = query.stream
        same_stream = stream is not None and any(stream.same_encode(s) for s in candidate.streams)
        if same_stream:
            reasons.append("video_stream_match")
            rank += STREAM_BONUS

        duration = duration_score(query.duration_us, candidate.durations)
        if same_duration(query.duration_us, candidate.durations):
            reasons.append("duration_match")
        elif duration >= DURATION_BONUS / 2:
            reasons.append("duration_similarity")
        elif duration < 0:
            reasons.append("duration_mismatch")
        rank += duration

        fingerprint = conflict = False
        if candidate.kind == "provisional_file":
            match, bonus, conflict = _fingerprint(query, candidate)
            if match is not None:
                reasons.append(match)
                rank += bonus
                fingerprint = True

        named = max(title, filename) >= NAME_FLOOR
        if rank < THRESHOLD or not (named or same_stream or fingerprint):
            return None
        if conflict:
            reasons.append("fingerprint_conflict")
            rank *= FINGERPRINT_CONFLICT
        return Scored(rank, candidate.kind, candidate.id, reasons)


def load_index(session: Session) -> Index:
    """Load every video and provisional record with their names and durations, without
    the ignored phrases, in five queries."""
    ignored = ignored_pattern(session.scalars(select(IgnoredPhrase.phrase)))
    videos: dict[int, Candidate] = {}
    for video_id, name in session.execute(select(Video.id, Video.name)):
        videos[video_id] = Candidate("video", video_id)
        videos[video_id].add_title(name_forms(name, has_extension=False, ignored=ignored))
    for video_id, filename in session.execute(
        select(File.video_id, FileFilename.filename)
        .join(FileFilename, FileFilename.file_id == File.id)
        .where(File.video_id.is_not(None))
    ):
        if video_id in videos:
            videos[video_id].add_name(name_forms(filename, ignored=ignored))
    for video_id, duration, codec, stream_bytes in session.execute(
        select(File.video_id, File.duration_us, File.video_codec, FileVideoStream.byte_size)
        .outerjoin(FileVideoStream, FileVideoStream.file_id == File.id)
        .where(File.video_id.is_not(None))
    ):
        if video_id in videos:
            videos[video_id].add_duration(duration)
            if stream_bytes is not None:
                videos[video_id].streams.append(VideoStream(stream_bytes, codec, duration))

    provisional: dict[int, Candidate] = {}
    for file in session.scalars(select(File).where(File.is_provisional).order_by(File.id)):
        candidate = Candidate(
            "provisional_file",
            file.id,
            hash_algorithm=file.hash_algorithm,
            full_hash=file.full_hash,
            byte_size=file.byte_size,
        )
        candidate.add_duration(file.duration_us)
        provisional[file.id] = candidate
    for file_id, filename in session.execute(
        select(FileFilename.file_id, FileFilename.filename)
        .join(File, File.id == FileFilename.file_id)
        .where(File.is_provisional)
    ):
        provisional[file_id].add_name(name_forms(filename, ignored=ignored))
    return Index([*videos.values(), *provisional.values()], ignored)


class IndexCache:
    """The index of one database, loaded again only once the catalog has changed.

    Every catalog change saves a receipt with it, and receipts are kept (docs/SCHEMA.md
    ``operation_receipts``), so the index is current while the latest receipt is the same."""

    def __init__(self) -> None:
        self._lock = Lock()  # Pages opened at the same time wait for one load.
        self._loaded: tuple[str | None, Index] | None = None

    def get(self, session: Session) -> Index:
        """The index of the catalog as ``session``, a read transaction, sees it."""
        latest = session.scalar(
            select(OperationReceipt.operation_id).order_by(text("rowid DESC")).limit(1)
        )
        with self._lock:
            if self._loaded is None or self._loaded[0] != latest:
                self._loaded = (latest, load_index(session))
            return self._loaded[1]


def query_for_file(session: Session, file: File) -> Query:
    """A query from a catalog file: all its encountered names, its duration, video stream, and
    fingerprint."""
    size = file.video_stream_bytes
    filenames = list(
        session.scalars(select(FileFilename.filename).where(FileFilename.file_id == file.id))
    )
    return Query(
        filenames=filenames,
        duration_us=file.duration_us,
        stream=None if size is None else VideoStream(size, file.video_codec, file.duration_us),
        hash_algorithm=file.hash_algorithm,
        full_hash=file.full_hash,
        byte_size=file.byte_size,
        exclude_video_id=file.video_id,
        exclude_file_id=file.id,
    )
