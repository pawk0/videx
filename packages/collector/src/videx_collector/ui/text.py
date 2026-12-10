"""Notes shown in table cells: a row's message and warnings, as sentences."""

from collections.abc import Iterable

_ENDINGS = (".", "!", "?", "…")


def sentence(text: str) -> str:
    """``text`` ending as a sentence: a period added unless it already ends like one."""
    text = text.strip()
    return text if not text or text.endswith(_ENDINGS) else f"{text}."


def notes_line(parts: Iterable[str]) -> str:
    """The non-empty parts as one line of sentences, for a table cell."""
    return " ".join(s for part in parts if (s := sentence(part)))


def notes_lines(parts: Iterable[str]) -> str:
    """The non-empty parts one per line, for a tooltip."""
    return "\n".join(s for part in parts if (s := sentence(part)))
