"""Starting names for a new video, taken from a filename (docs/DESIGN.md "Identification
workflow"). They only fill in a form the user edits; nothing is saved from here."""

import re
import unicodedata
from itertools import pairwise

from videx_server.naming.engine import split_extension
from videx_server.naming.ignored import remove_phrases

_TAG_RE = re.compile(r"\[[^\[\]]*\]")
# The number a downloader adds to a repeated filename: "Name (1)", "Name(1)". At most two digits,
# so a year stays; a name that is nothing else is kept.
_DUPLICATE_RE = re.compile(r"(?<=[^\s_])(?:[\s_]*\(\d{1,2}\))+$")
# Hyphen and dash look-alikes, from the Unicode hyphen to the horizontal bar, and the minus sign.
_DASH_RE = re.compile("[\u2010-\u2015\u2212]")
_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})
# A dot that separates words, or (captured) dots that belong to a date, a codec label, or a
# single-digit decimal such as "v1.5" or "5.1".
_DOT_RE = re.compile(
    r"((?<!\d)(?:(?:19|20)\d\d\.\d\d\.\d\d|\d\d\.\d\d\.(?:19|20)\d\d)(?!\d)"
    r"|(?<![^\W_])[hx]\.26[45](?![^\W_])"
    r"|(?<!\d)\d\.\d(?![^\W_]))"
    r"|\.",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[^\W_]+(?:'[^\W_]+)*")
_EPISODE_RE = re.compile(r"s\d{1,2}e\d{1,3}", re.IGNORECASE)


def plain_title(filename: str) -> str:
    """The filename as written, without its extension and bracketed tags."""
    stem, _ = split_extension(filename)
    return " ".join(_TAG_RE.sub(" ", stem).split())


def suggested_title(filename: str, ignored: re.Pattern[str] | None = None) -> str:
    """``plain_title`` tidied: ``file.name—something.mkv`` gives ``File Name-Something``.

    - A downloader's duplicate number at the end, such as ``(1)``, is removed.
    - Phrases that ``ignored`` matches (``ignored_pattern``) are removed, unless nothing else is
      left.
    - Dashes become ``-`` and curly quotes straight ones.
    - Underscores become spaces. Dots do too when nothing else separates the words, so
      ``Mr. Smith`` keeps its dot.
    - Words are capitalized only when the name has no capitalized word of its own; labels such
      as ``NASA`` or ``WEB-DL`` do not count. Otherwise its case is taken as intended.
    """
    title = unicodedata.normalize("NFC", plain_title(filename))
    title = _DUPLICATE_RE.sub("", title)
    if ignored is not None:
        shorter = remove_phrases(title, ignored)
        title = shorter if _WORD_RE.search(shorter) else title
    title = _DASH_RE.sub("-", title).translate(_QUOTES)
    if " " not in title and "_" not in title:
        title = _DOT_RE.sub(lambda m: m[1] or " ", title)
    title = " ".join(title.replace("_", " ").split())
    if not _has_capitalized_word(title):
        title = _WORD_RE.sub(lambda m: _capitalize(m[0]), title)
    return title


def _has_capitalized_word(text: str) -> bool:
    return any(a.isupper() and b.islower() for a, b in pairwise(text))


def _capitalize(word: str) -> str:
    if _EPISODE_RE.fullmatch(word):
        return word.upper()
    if any(c.isdigit() for c in word):  # "1080p", "x264", "2nd"
        return word
    return word[0].upper() + word[1:]
