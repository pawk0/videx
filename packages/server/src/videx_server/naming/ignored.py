"""Phrases left out when names are compared, such as text a website adds to every filename
(docs/DESIGN.md "Ignored phrases"). They only affect possible matches
(services/matching.py), never a stored or proposed filename."""

import re
import unicodedata
from collections.abc import Iterable
from itertools import pairwise

# Apostrophe-like marks. They are unified before Unicode decomposition, which would otherwise
# turn an acute accent (U+00B4) used as an apostrophe into a space and split the word.
_APOSTROPHE_RE = re.compile("[`\u00b4\u02b9\u02bb\u02bc\u02bd\u2018\u2019\u201b\u2032]")
CAMEL_RE = re.compile(r"(?<=[a-z])(?=[A-Z])")
_WORD_RE = re.compile(r"[^\W_]+")

# A phrase starts and ends where a word does, also within CamelCase, but not at the apostrophe
# of a word such as "don't".
_CAMEL = rf"(?-i:{CAMEL_RE.pattern})"
_START = rf"(?:(?<![^\W_])(?<![^\W\d_]')|{_CAMEL})"
_END = rf"(?:(?![^\W_])(?!'[^\W\d_])|{_CAMEL})"


def fold(text: str) -> str:
    """``text`` with one kind of apostrophe and without accents, in its original case."""
    if text.isascii() and "`" not in text:
        return text
    text = unicodedata.normalize("NFKD", _APOSTROPHE_RE.sub("'", text))
    return "".join(c for c in text if not unicodedata.combining(c))


def phrase_pattern(phrase: str) -> str:
    """The regular expression for one phrase. Raises ``ValueError`` with a sentence for the user
    when it cannot be ignored. Phrases that differ only in case may give different ones."""
    words: list[str] = _WORD_RE.findall(CAMEL_RE.sub(" ", fold(phrase)))
    if not words:
        raise ValueError("The phrase needs at least one letter or digit.")
    if "[" in phrase or "]" in phrase:
        raise ValueError("The phrase cannot contain brackets; bracketed text is always ignored.")
    pattern = words[0]
    for previous, word in pairwise(words):
        # Words may be written together, but "7 10" is not "710".
        together = not (previous[-1].isdigit() and word[0].isdigit())
        pattern += (r"[\W_]*" if together else r"[\W_]+") + word
    return pattern


def ignored_pattern(phrases: Iterable[str]) -> re.Pattern[str] | None:
    """What matches any of ``phrases`` in a name passed through ``fold``, whatever its case and
    the separators between its words; None without phrases."""
    # The longest first, so that a phrase starting with another is removed whole.
    patterns = sorted({phrase_pattern(p) for p in phrases}, key=lambda p: (-len(p), p))
    if not patterns:
        return None
    return re.compile(f"{_START}(?:{'|'.join(patterns)}){_END}", re.IGNORECASE)
