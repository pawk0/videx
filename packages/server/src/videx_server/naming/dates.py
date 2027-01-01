"""Full dates in filenames and titles, for comparing names (services/matching.py).

Recognized are a year, month, and day in these forms, where ``-`` stands for any one separator:

- ``2024-05-12`` and ``20240512``
- ``12-05-2024``, read as day first and as month first
- ``24-05-12`` (not with spaces), read as year, day, or month first
- ``12 May 2024``, ``May 12th, 2024``, and ``2024 May 12``, with English month names

Anything less, such as ``May 2024``, is no date here, nor is ``240512``, which may as well be a
time or a number.
"""

import re
from dataclasses import dataclass
from datetime import date

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

_START = r"(?<![^\W_])"
_END = r"(?:(?![^\W_])|(?=T\d))"  # A time may follow, as in 2024-05-12T14-30.
_DASHES = r"\-\u2010-\u2015\u2212"
_YEAR = r"(?:19|20)\d\d"
_DAY = r"(\d\d?)(?:st|nd|rd|th)?"
_MONTH = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_GAP = r"[\W_]{0,3}"
_DIGIT_GAP = r"[\W_]{1,3}"


def _pattern(body: str) -> re.Pattern[str]:
    return re.compile(f"{_START}{body}{_END}", re.IGNORECASE)


# Each pattern with the orders its three parts may be in, the likeliest first. Patterns are tried
# in turn, so a name with several dates is compared by the one written least ambiguously.
_PATTERNS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (_pattern(rf"({_YEAR})(?P<s>[{_DASHES}._ ]?)(\d\d)(?P=s)(\d\d)"), ("ymd",)),
    # Single digits only with a dash: "2019.5.1" is rather a year and an audio label.
    (_pattern(rf"({_YEAR})(?P<s>[{_DASHES}])(\d\d?)(?P=s)(\d\d?)"), ("ymd",)),
    (_pattern(rf"{_DAY}{_GAP}{_MONTH}{_GAP}({_YEAR})"), ("dmy",)),
    (_pattern(rf"{_MONTH}{_GAP}{_DAY}{_DIGIT_GAP}({_YEAR})"), ("mdy",)),
    (_pattern(rf"({_YEAR}){_GAP}{_MONTH}{_GAP}{_DAY}"), ("ymd",)),
    (_pattern(rf"(\d\d?)(?P<s>[{_DASHES}._])(\d\d?)(?P=s)({_YEAR})"), ("dmy", "mdy")),
    (_pattern(rf"(\d\d)(?P<s> )(\d\d)(?P=s)({_YEAR})"), ("dmy", "mdy")),
    (_pattern(rf"(\d\d)(?P<s>[{_DASHES}._])(\d\d)(?P=s)(\d\d)"), ("ymd", "dmy", "mdy")),
)


@dataclass(frozen=True, slots=True)
class Reading:
    """One way to read a date. ``order`` (such as ``dmy``) is None when there is no other way."""

    day: date
    order: str | None = None


@dataclass(frozen=True, slots=True)
class FoundDate:
    start: int
    end: int
    readings: tuple[Reading, ...]  # At least one, the likeliest first.


def find_date(text: str) -> FoundDate | None:
    """The date in ``text``, or None. Impossible ones, such as February 30, are no dates."""
    for pattern, orders in _PATTERNS:
        for match in pattern.finditer(text):
            separator = pattern.groupindex.get("s")
            parts = [part for i, part in enumerate(match.groups(), 1) if i != separator]
            days: dict[date, str] = {}
            for order in orders:
                if day := _date(dict(zip(order, parts, strict=True))):
                    days.setdefault(day, order)
            if days:
                several = len(days) > 1
                readings = tuple(Reading(d, o if several else None) for d, o in days.items())
                return FoundDate(match.start(), match.end(), readings)
    return None


def _date(parts: dict[str, str]) -> date | None:
    month = parts["m"]
    year = int(parts["y"])
    if len(parts["y"]) == 2:
        year += 2000 if year < 70 else 1900
    try:
        number = int(month) if month.isdecimal() else _MONTHS.index(month[:3].lower()) + 1
        return date(year, number, int(parts["d"]))
    except ValueError:
        return None
