"""Work items whose state changes only along a fixed table: collection and rename rows.

The UI thread owns every item (docs: ``batch.py``); background work changes copies. Either way,
a state change the table does not allow is a programming error, raised as ``InvalidTransition``.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from videx_collector.hashing import HashResult


class InvalidTransition(ValueError):
    """A state change an item's lifecycle does not allow: a programming error."""


class Lifecycle[S: str]:
    """Mixin for a dataclass with ``state`` and ``message`` fields.

    Subclasses set ``TRANSITIONS`` (each state to the states it may become) and ``NOUN`` (what
    an item is called in error messages) as class attributes.
    """

    TRANSITIONS: Mapping[S, frozenset[S]]
    NOUN: str
    state: S
    message: str

    def move_to(self, state: S, message: str) -> None:
        if state not in self.TRANSITIONS[self.state]:
            raise InvalidTransition(f"a {self.state} {self.NOUN} cannot become {state}")
        self.state, self.message = state, message


@dataclass(frozen=True, slots=True)
class SavedFile:
    """A local file the catalog confirmed saving, and the snapshot it was saved from.

    Renaming and trashing act only on these, and check the snapshot before touching the file.
    """

    path: Path
    file_id: int
    hashed: HashResult
