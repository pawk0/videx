"""One file's row in the window's table: its texts, tooltips, colors and sort order."""

import sys
from typing import override

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QTableWidgetItem

from videx_collector.collecting import CollectedFile, CollectState
from videx_collector.ui.text import notes_line, notes_lines
from videx_contracts.common import Assessment

COLUMNS = ["File", "Status", "Catalog", "Video", "Assessment", "Details"]
STATE_LABELS: dict[CollectState, str] = {
    "queued": "Queued",
    "saved": "Saved",
    "review": "Needs review",
    "merge_required": "Merge in catalog",
    "uncertain": "Unconfirmed — retry",
    "failed": "Failed",
}
# Sort order for the Status column: what needs attention first.
STATE_ORDER: dict[CollectState, int] = {
    "failed": 0,
    "uncertain": 1,
    "review": 2,
    "merge_required": 3,
    "queued": 4,
    "saved": 5,
}
# Light backgrounds with a fixed dark text color, so cells stay readable in dark themes too.
STATE_COLORS: dict[CollectState, str] = {
    "saved": "#d6efd8",
    "review": "#fdf0c2",
    "merge_required": "#fdf0c2",
    "uncertain": "#ffdcb8",
    "failed": "#f7cfcf",
}
STATE_TEXT_COLOR = "#1b1b1b"
# Sort order for the Assessment column: the files to keep first.
ASSESSMENT_ORDER: dict[Assessment, int] = {
    "kept": 0,
    "needs_upgrade": 1,
    "unreviewed": 2,
    "superseded": 3,
    "rejected": 4,
}
# What an identity tag's status means, short for the cell and in full for its tooltip
# (docs/API.md section 4); "absent" and "consistent" need no note.
TAG_NOTES: dict[str, tuple[str, str]] = {
    "conflicting": (
        "Videx tag out of date",
        (
            "The [vx-…] tag in the filename does not match this file's catalog record. "
            "Renaming replaces it."
        ),
    ),
    "ambiguous": (
        "Videx tag unclear",
        (
            "The filename has several [vx-…] tags, or its tag matches several catalog files. "
            "Renaming waits until the filename is fixed."
        ),
    ),
    "malformed": (
        "Videx tag unreadable",
        (
            "The filename has a [vx-…] tag that cannot be read. "
            "Renaming waits until the filename is fixed."
        ),
    ),
    "unresolved": (
        "Videx tag unknown",
        "The [vx-…] tag in the filename matches no file in the catalog.",
    ),
}


def video_cell(item: CollectedFile) -> tuple[str, str]:
    """The Video column's text and tooltip; empty before the catalog was asked."""
    ident = item.identification
    if ident is None:
        return "", ""
    parts: list[str] = []
    tips: list[str] = []
    if (match := ident.exact_match) is not None:
        parts.append(f"v{match.video_id}" if match.video_id else "unidentified")
        tips.append(
            f"The catalog has this exact file as #{match.id}"
            + (f", assigned to video v{match.video_id}." if match.video_id else ", unassigned.")
        )
    elif item.result is not None and item.result.created:
        # Asked before the save: a new file is unassigned.
        parts.append("unidentified")
        tips.append(
            f"New in the catalog as #{item.result.file_id}, not assigned to a video yet. "
            "Use Open in catalog to see possible matches and assign it."
        )
    elif item.result is not None:
        parts.append("in the catalog")
        tips.append("Saved; use Refresh status to see its video and assessment.")
    else:
        parts.append("not in the catalog")
        tips.append("The catalog has no file with these exact bytes.")
    if (note := TAG_NOTES.get(ident.identity_hint.status)) is not None:
        parts.append(note[0])
        tips.append(note[1])
    return " · ".join(parts), "\n\n".join(tips)


def video_sort_key(item: CollectedFile, text: str) -> tuple[int, int, str]:
    """Rows assigned to a video by video id as a number, so v9 comes before v10; then the
    other answers by their text; rows not asked yet last."""
    if video_id := _video_id(item):
        return 0, video_id, text.casefold()
    return (1 if text else 2), 0, text.casefold()


def known_assessment(item: CollectedFile) -> Assessment | None:
    """The file's assessment when the catalog was last asked; None when it is not known."""
    ident = item.identification
    if ident is None:
        return None
    if ident.exact_match is not None:
        return ident.exact_match.assessment
    # Asked before the save: a new file is unreviewed.
    return "unreviewed" if item.result is not None and item.result.created else None


def assessment_sort_key(item: CollectedFile, assessment: Assessment | None) -> tuple[int, int, str]:
    """By ``ASSESSMENT_ORDER``, then by video id; rows without a video come last in their
    group, and rows without an assessment last of all."""
    order = len(ASSESSMENT_ORDER) if assessment is None else ASSESSMENT_ORDER[assessment]
    return order, _video_id(item) or sys.maxsize, ""


def _video_id(item: CollectedFile) -> int | None:
    ident = item.identification
    return None if ident is None or ident.exact_match is None else ident.exact_match.video_id


class SortItem(QTableWidgetItem):
    """A cell that sorts by an explicit key instead of its display text."""

    def __init__(self, text: str, key: tuple[int, str] | tuple[int, int, str]) -> None:
        super().__init__(text)
        self.key = key

    @override
    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, SortItem):
            return self.key < other.key
        return super().__lt__(other)


def row_cells(item: CollectedFile) -> list[SortItem]:
    """The cells of ``item``'s row, one for each of ``COLUMNS``."""
    file_id = item.catalog_file_id
    catalog = "" if file_id is None else f"#{file_id}"
    catalog_key = sys.maxsize if file_id is None else file_id
    if item.result is not None:
        catalog_tip = f"Saved as catalog file {catalog}. Double-click to open it."
    elif file_id is not None:
        catalog_tip = (
            f"The same bytes are catalog file {catalog}, but this encounter is not "
            "saved yet. Double-click to open it."
        )
    else:
        catalog_tip = ""
    video, video_tip = video_cell(item)
    assessment = known_assessment(item)
    notes = [item.message, *item.warnings]
    details = notes_line(notes)
    cells = [
        SortItem(item.path.name, (0, item.path.name.casefold())),
        SortItem(STATE_LABELS[item.state], (STATE_ORDER[item.state], "")),
        SortItem(catalog, (catalog_key, "")),
        SortItem(video, video_sort_key(item, video)),
        SortItem((assessment or "").replace("_", " "), assessment_sort_key(item, assessment)),
        SortItem(details, (0 if details else 1, details.casefold())),
    ]
    cells[0].setToolTip(str(item.path))
    cells[1].setToolTip(cells[1].text())
    cells[2].setToolTip(catalog_tip)
    if item.result is None and file_id is not None:
        font = cells[2].font()
        font.setItalic(True)  # Known, but this encounter is not saved.
        cells[2].setFont(font)
    cells[3].setToolTip(video_tip)
    if assessment is not None:
        cells[4].setToolTip(
            "The assessment when the catalog was last asked. Use Refresh status to ask again."
        )
    cells[5].setToolTip(notes_lines(notes))
    if color := STATE_COLORS.get(item.state):
        cells[1].setBackground(QColor(color))
        cells[1].setForeground(QColor(STATE_TEXT_COLOR))
    return cells
