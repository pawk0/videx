"""What a listing shows, to and from query parameters: sorting, filters, and review queues."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import ClassVar, Self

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


@dataclass(frozen=True, slots=True)
class CompareQueue:
    """Videos with files to compare: once a video has none left, it moves on to the next."""

    NAME: ClassVar[str] = "compare"
    listing: browse.Listing
    text: str | None
    clip: str | None = None

    @classmethod
    def parse(cls, get: Callable[[str], str | None]) -> Self | None:
        if get("queue") != cls.NAME:
            return None
        listing = browse.Listing.parse(browse.VIDEO_SORTS, get("sort"), get("dir"), None, None)
        return cls(listing, get("q") or None, clip_param(get("clip")))

    @property
    def params(self) -> dict[str, object]:
        """Query parameters (or hidden form fields) that carry the queue along."""
        return {
            "queue": self.NAME,
            "q": self.text,
            "clip": self.clip,
            **sort_params(self.listing),
        }

    def position(
        self, session: Session, item_id: int, anchor: browse.Anchor | None = None
    ) -> browse.QueuePosition:
        return browse.compare_queue(
            session,
            item_id,
            self.listing,
            self.text,
            self.clip,
            anchor,
        )

    def anchor(self, session: Session, video_id: int) -> browse.Anchor | None:
        """Where the video sorts now, to hold its place while deciding (none by number)."""
        if self.listing.sort == "id":
            return None
        return browse.queue_anchor(session, video_id, self.listing)
