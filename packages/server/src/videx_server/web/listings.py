"""What a listing shows, to and from query parameters: sorting, filters, and review queues."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, ClassVar, Self, cast

from sqlalchemy.orm import Session

from videx_contracts.common import ASSESSMENTS
from videx_contracts.detections import DETECTION_CODES
from videx_server.services import browse
from videx_server.web.templating import query_url


def sort_params(listing: browse.Listing) -> dict[str, object]:
    """Query parameters that reproduce a listing's order."""
    return {
        "sort": None if listing.sort == "id" else listing.sort,
        "dir": "desc" if listing.descending else None,
    }


def listing_params(listing: browse.Listing, filters: dict[str, object]) -> dict[str, object]:
    """Query parameters that reproduce a listing, for sort headers and page links."""
    return {
        **filters,
        **sort_params(listing),
        "per_page": None if listing.per_page == browse.DEFAULT_PER_PAGE else listing.per_page,
    }


def int_param(value: str | None) -> int | None:
    try:
        return int(value or 0) or None
    except ValueError:
        return None


def _issue_param(value: str | None) -> str | None:
    """The ``issue`` filter: a detection code, ``any``, ``none``, or ``None`` for anything else."""
    return value if value in (browse.ANY_ISSUE, browse.NO_ISSUE, *DETECTION_CODES) else None


def clip_param(value: str | None) -> str | None:
    """The video list's ``clip`` filter, or ``None`` for anything unknown."""
    return value if value in browse.CLIP_FILTERS else None


# The ``fingerprint`` filter's values, as the ``provisional`` flag they stand for.
FINGERPRINT_FILTERS = {"complete": False, "provisional": True}


def file_filters(get: Callable[[str], str | None]) -> browse.FileFilters:
    """The file list's filters from query parameters; anything unknown is ignored."""
    video: int | str | None = get("video") or None
    if video not in (browse.ASSIGNED, browse.UNIDENTIFIED_FILTER):
        number = int_param(get("video"))
        video = number if number and number > 0 else None
    assessment = get("assessment") or None
    fingerprint = get("fingerprint") or None
    return browse.FileFilters(
        text=get("q") or None,
        video=video,
        assessment=assessment if assessment in ASSESSMENTS else None,
        provisional=FINGERPRINT_FILTERS.get(fingerprint) if fingerprint else None,
        issue=_issue_param(get("issue")),
        checks=checks if (checks := get("checks")) in browse.CHECKS_FILTERS else None,
    )


def file_filter_params(filters: browse.FileFilters) -> dict[str, object]:
    """Query parameters that reproduce ``filters``."""
    fingerprint = next(
        (k for k, v in FINGERPRINT_FILTERS.items() if v == filters.provisional), None
    )
    return {
        "video": filters.video,
        "q": filters.text,
        "assessment": filters.assessment,
        "fingerprint": None if filters.provisional is None else fingerprint,
        "issue": filters.issue,
        "checks": filters.checks,
    }


def file_list_title(filters: browse.FileFilters) -> str:
    """What the filtered list holds, such as "Unidentified · Unreviewed"."""
    parts = []
    if filters.video == browse.UNIDENTIFIED_FILTER:
        parts.append("Unidentified")
    elif filters.video == browse.ASSIGNED:
        parts.append("Assigned")
    if filters.assessment:
        parts.append(filters.assessment.replace("_", " ").capitalize())
    if filters.provisional is not None:
        parts.append("Provisional" if filters.provisional else "Complete fingerprint")
    return " · ".join(parts)


# Review queues: a page opened from a list to go through one by one carries that list's
# search, filters and sort, so a decision can move on to the item that followed it.
# The queue carries the list's assessment filter under another name: its fields go into forms
# that post an ``assessment`` of their own, such as "Assign & keep".
_QUEUE_KEYS = {"assessment": "queue_assessment"}


@dataclass(frozen=True, slots=True)
class UnidentifiedQueue:
    """The unidentified files queue: assigning a file moves on to the next.

    It carries the file list's filters, of which the list shows unidentified files only.
    """

    NAME: ClassVar[str] = "unidentified"
    listing: browse.Listing
    filters: browse.FileFilters

    @classmethod
    def parse(cls, get: Callable[[str], str | None]) -> Self | None:
        if get("queue") != cls.NAME:
            return None
        listing = browse.Listing.parse(browse.FILE_SORTS, get("sort"), get("dir"), None, None)
        filters = file_filters(lambda name: get(_QUEUE_KEYS.get(name, name)))
        return cls(listing, replace(filters, video=browse.UNIDENTIFIED_FILTER))

    @property
    def params(self) -> dict[str, object]:
        """Query parameters (or hidden form fields) that carry the queue along."""
        filters = file_filter_params(self.filters)
        return {
            "queue": self.NAME,
            **{_QUEUE_KEYS.get(k, k): v for k, v in filters.items() if k != "video"},
            **sort_params(self.listing),
        }

    @property
    def list_url(self) -> str:
        """The list the queue goes through."""
        return query_url(
            "/files", {**file_filter_params(self.filters), **sort_params(self.listing)}
        )

    def position(self, session: Session, item_id: int) -> browse.QueuePosition:
        return browse.unidentified_queue(session, item_id, self.listing, self.filters)


# How many videos the compare queue holds in place. They travel in every link of the queue, so
# this keeps its URLs well within what servers and proxies accept; the latest ones are kept.
MAX_HELD = 100


def _held_param(value: str | None) -> dict[int, browse.Anchor]:
    """``CompareQueue.held`` from its query parameter; anything invalid is ignored."""
    try:
        entries: Any = json.loads(value or "[]")
    except ValueError:
        return {}
    held: dict[int, browse.Anchor] = {}
    if isinstance(entries, list):
        for entry in cast(list[Any], entries):
            match entry:
                case [int(video_id), sort_value]:
                    anchor = browse.Anchor.of(cast(object, sort_value))
                    if anchor is not None:
                        held[video_id] = anchor
                case _:
                    pass
    return dict(list(held.items())[-MAX_HELD:])


@dataclass(frozen=True, slots=True)
class CompareQueue:
    """Videos with files to compare: once a video has none left, it moves on to the next.

    ``held`` has the videos already gone past whose sort value the decisions made on them
    changed, with the value each had when the queue opened it (``browse.Anchor``). They keep
    their place, so going on never leads back to one of them.
    """

    NAME: ClassVar[str] = "compare"
    listing: browse.Listing
    text: str | None
    clip: str | None = None
    held: Mapping[int, browse.Anchor] = field(default_factory=dict)

    @classmethod
    def parse(cls, get: Callable[[str], str | None]) -> Self | None:
        if get("queue") != cls.NAME:
            return None
        listing = browse.Listing.parse(browse.VIDEO_SORTS, get("sort"), get("dir"), None, None)
        return cls(listing, get("q") or None, clip_param(get("clip")), _held_param(get("held")))

    @property
    def params(self) -> dict[str, object]:
        """Query parameters (or hidden form fields) that carry the queue along."""
        return {
            "queue": self.NAME,
            "q": self.text,
            "clip": self.clip,
            **sort_params(self.listing),
            "held": self._held_text,
        }

    def position(
        self, session: Session, item_id: int, anchor: browse.Anchor | None = None
    ) -> browse.QueuePosition:
        anchors = self.held if anchor is None else {**self.held, item_id: anchor}
        return browse.compare_queue(
            session,
            item_id,
            self.listing,
            self.text,
            self.clip,
            anchors,
        )

    @property
    def _held_text(self) -> str | None:
        if not self.held:
            return None
        entries = [[video_id, anchor.value] for video_id, anchor in self.held.items()]
        return json.dumps(entries, separators=(",", ":"))

    def anchor(self, session: Session, video_id: int) -> browse.Anchor | None:
        """Where the video sorts, to hold its place while deciding (none by number): where it
        is held if the queue already went past it, else where it sorts now."""
        if self.listing.sort == "id":
            return None
        return self.held.get(video_id) or browse.queue_anchor(session, video_id, self.listing)

    def leaving(self, session: Session, video_id: int, anchor: browse.Anchor | None) -> Self:
        """The queue to go on with from ``video_id``, opened at ``anchor``: it holds the video's
        place when the decisions made on it changed where it sorts."""
        if anchor is None or self.listing.sort == "id":
            return self
        if browse.queue_anchor(session, video_id, self.listing) == anchor:
            return self
        others = [(i, a) for i, a in self.held.items() if i != video_id]
        return replace(self, held=dict([*others, (video_id, anchor)][-MAX_HELD:]))
