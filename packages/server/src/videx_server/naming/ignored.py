"""Phrases left out of names, such as text a website adds to every filename (docs/DESIGN.md
"Ignored phrases"). They only affect possible matches (services/matching.py) and the name
suggested for a new video (``naming/titles.py``), never a stored or proposed filename."""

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

_GAP = "\0"  # Stands for a removed phrase; no filename or title has one.
_SEPARATORS = r"[\s_,;:|~\-\u2010-\u2015\u2212\u2022]*"
_GAP_OR_PARENTHESES = rf"(?:{_GAP}|\({_SEPARATORS}{_GAP}(?:{_SEPARATORS}{_GAP})*{_SEPARATORS}\))"
# Dots count only right beside a phrase, so that "Mr. Smith Jr. - Blah" keeps them.
_GAPS_RE = re.compile(
    rf"(?P<before>{_SEPARATORS}\.*){_GAP_OR_PARENTHESES}"
    rf"(?:{_SEPARATORS}\.*{_GAP_OR_PARENTHESES})*(?P<after>\.*{_SEPARATORS})"
)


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


def remove_phrases(name: str, ignored: re.Pattern[str]) -> str:
    """``name`` without the phrases ``ignored`` matches and the separators they leave behind, but
    otherwise as written: ``Blah - Garden Tour`` gives ``Garden Tour``."""
    # The pattern is for folded text, so note which character each folded one comes from.
    folded: list[str] = []
    sources: list[int] = []
    for position, char in enumerate(name):
        for part in fold(char):
            folded.append(part)
            sources.append(position)
    sources.append(len(name))
    marked = ""
    end = 0
    for match in ignored.finditer("".join(folded)):
        marked += name[end : sources[match.start()]] + _GAP
        end = sources[match.end()]
    return _GAPS_RE.sub(_close_gap, marked + name[end:])


def _close_gap(gap: re.Match[str]) -> str:
    """The separator that stays where phrases were: none at either end of the name or next to a
    parenthesis, else the longer of the two around them."""
    before, after = gap.string[: gap.start()], gap.string[gap.end() :]
    if not before or not after or before[-1] in "([{" or after[0] in ")]}":
        return ""
    return max(gap["before"], gap["after"], key=len)
