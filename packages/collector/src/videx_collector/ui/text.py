"""How the collector words things: notes as sentences, sizes, times, and lists of files."""

from collections.abc import Iterable

from videx_collector.batch import Added
from videx_collector.trashing import Duplicate

_ENDINGS = (".", "!", "?", "…", ".)")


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


def format_bytes(value: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.2f} TB"


def format_duration(seconds: float) -> str:
    seconds = max(0, round(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def first_few(messages: list[str], limit: int = 3) -> str:
    """The first ``limit`` messages, and how many more there are."""
    text = "; ".join(messages[:limit])
    if len(messages) > limit:
        text += f" (and {len(messages) - limit} more)"
    return text


def counted(count: int, noun: str) -> str:
    """``count`` and the noun, in the plural unless there is exactly one."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def list_size(count: int) -> str:
    return "the list is empty" if count == 0 else f"{counted(count, 'file')} in the list"


def adding_message(added: Added, listed: int) -> str:
    """What adding files did, including what was left out and why."""
    selection = added.selection
    parts = [f"Added {counted(added.added, 'file')}; {list_size(listed)}."]
    if added.already_listed:
        parts.append(f"{added.already_listed} already listed.")
    if selection.left_out:
        parts.append(f"Left out {counted(selection.left_out, 'non-video file')}.")
    if selection.missing:
        parts.append(f"{counted(selection.missing, 'selected item')} could not be found.")
    for folder, subfolders in selection.unsearched[:2]:
        parts.append(
            f"{folder.name} has no videos directly inside; tick Include subfolders to look in "
            f"its {counted(subfolders, 'subfolder')}."
        )
    return " ".join(parts)


def duplicate_line(duplicate: Duplicate) -> str:
    """A confirmation line: the copy to trash and the one kept, by full path when their names
    alone would not tell them apart."""
    item, kept = duplicate.item.path, duplicate.kept.path
    if item.name == kept.name:
        return f"{item}  (kept: {kept})"
    return f"{item.name}  (kept: {kept.name})"
