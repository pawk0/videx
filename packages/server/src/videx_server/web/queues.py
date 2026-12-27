"""The lists that can be gone through one by one, and their saved queues.

Starting a queue saves the list's order (``videx_server.services.queues``); its pages then
carry only the queue's number, as ``?queue=17``.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import ClassVar, Self, override
from urllib.parse import parse_qsl

from sqlalchemy.orm import Session

from videx_server.db.models import ReviewQueue
from videx_server.services import browse, queues
from videx_server.web.listings import (
    clip_param,
    file_filter_params,
    file_filters,
    int_param,
    sort_params,
)
from videx_server.web.templating import query_url


class QueuedList(ABC):
    """A list with its search, filters and sort, whose items each have a page to decide on."""

    KIND: ClassVar[str]
    # The list's own page. An item's page is below it.
    PATH: ClassVar[str]

    @classmethod
    @abstractmethod
    def parse(cls, get: Callable[[str], str | None]) -> Self:
        """The list from its page's query parameters; anything unknown is ignored."""

    @property
    @abstractmethod
    def params(self) -> dict[str, object]:
        """Query parameters that reproduce the list."""

    @abstractmethod
    def items(self, session: Session) -> list[int]:
        """Every item the list shows, in its order."""

    @abstractmethod
    def waiting(self, session: Session) -> set[int]:
        """Every item the list shows: those still to be decided on."""

    @property
    def url(self) -> str:
        return query_url(self.PATH, self.params)

    @property
    def start_fields(self) -> dict[str, object]:
        """Form fields for ``POST /queues`` that start a queue of this list."""
        return {"kind": self.KIND, **{k: v for k, v in self.params.items() if v}}


@dataclass(frozen=True, slots=True)
class UnidentifiedFiles(QueuedList):
    """Unidentified files: assigning one moves on to the next."""

    KIND: ClassVar[str] = "unidentified"
    PATH: ClassVar[str] = "/files"
    listing: browse.Listing
    filters: browse.FileFilters

    @classmethod
    @override
    def parse(cls, get: Callable[[str], str | None]) -> Self:
        listing = browse.Listing.parse(browse.FILE_SORTS, get("sort"), get("dir"), None, None)
        return cls(listing, replace(file_filters(get), video=browse.UNIDENTIFIED_FILTER))

    @property
    @override
    def params(self) -> dict[str, object]:
        return {**file_filter_params(self.filters), **sort_params(self.listing)}

    @override
    def items(self, session: Session) -> list[int]:
        return browse.unidentified_ids(session, self.filters, self.listing)

    @override
    def waiting(self, session: Session) -> set[int]:
        return set(browse.unidentified_ids(session, self.filters))


@dataclass(frozen=True, slots=True)
class VideosToCompare(QueuedList):
    """Videos with files to compare: once a video has none left, it moves on to the next."""

    KIND: ClassVar[str] = "compare"
    PATH: ClassVar[str] = "/videos"
    listing: browse.Listing
    text: str | None
    clip: str | None

    @classmethod
    @override
    def parse(cls, get: Callable[[str], str | None]) -> Self:
        listing = browse.Listing.parse(browse.COMPARE_SORTS, get("sort"), get("dir"), None, None)
        return cls(listing, get("q") or None, clip_param(get("clip")))

    @property
    @override
    def params(self) -> dict[str, object]:
        return {
            "q": self.text,
            "clip": self.clip,
            "files": "to_compare",
            **sort_params(self.listing),
        }

    @override
    def items(self, session: Session) -> list[int]:
        return browse.to_compare_ids(session, self.text, self.clip, self.listing)

    @override
    def waiting(self, session: Session) -> set[int]:
        return set(browse.to_compare_ids(session, self.text, self.clip))


LISTS: dict[str, type[QueuedList]] = {
    listed.KIND: listed for listed in (UnidentifiedFiles, VideosToCompare)
}


@dataclass(frozen=True, slots=True)
class Queue:
    """A saved queue: the list it was started from, and that list's items at the time.

    An item is done once the list would no longer show it. Items the list has come to show
    since are not in the queue.
    """

    id: int
    source: QueuedList
    item_ids: list[int]

    @property
    def params(self) -> dict[str, object]:
        """The query parameter that carries the queue along."""
        return {"queue": self.id}

    @property
    def list_url(self) -> str:
        return self.source.url

    def item_url(self, item_id: int, **params: object) -> str:
        return query_url(f"{self.source.PATH}/{item_id}", self.params, **params)

    def position(self, session: Session, item_id: int) -> queues.QueuePosition:
        return queues.position(self.item_ids, self.source.waiting(session), item_id)

    def first_waiting(self, session: Session) -> int | None:
        waiting = self.source.waiting(session)
        return next((i for i in self.item_ids if i in waiting), None)


def start(session: Session, source: QueuedList, now: datetime) -> Queue | None:
    """Save a queue of what the list shows now, or nothing when it is empty."""
    item_ids = source.items(session)
    if not item_ids:
        return None
    query = source.url.partition("?")[2]
    return Queue(queues.save(session, source.KIND, query, item_ids, now), source, item_ids)


def load(session: Session, queue_id: int | None, kind: str | None = None) -> Queue | None:
    """A saved queue, or ``None`` when it is gone or not of the ``kind`` wanted."""
    row = None if queue_id is None else session.get(ReviewQueue, queue_id)
    if row is None or kind not in (None, row.kind):
        return None
    source = LISTS[row.kind].parse(dict(parse_qsl(row.list_query)).get)
    return Queue(row.id, source, queues.item_ids_of(row))


def queue_param(
    session: Session, get: Callable[[str], str | None], source: type[QueuedList]
) -> Queue | None:
    """The queue a page or form of ``source``'s items was opened in, if any."""
    return load(session, int_param(get("queue")), source.KIND)
