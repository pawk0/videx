"""What a listing shows, to and from query parameters: sorting and filters."""

from collections.abc import Callable

from videx_contracts.detections import DETECTION_CODES
from videx_server.services import browse
from videx_server.web.templating import ASSESSMENT_LABELS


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
    """A whole number other than 0 that the database can hold, else ``None``."""
    try:
        number = int(value or 0)
    except ValueError:
        return None
    return number if number and abs(number) < 2**63 else None


def _issue_param(value: str | None) -> str | None:
    """The ``issue`` filter: a detection code, ``any``, ``none``, or ``None`` for anything else."""
    return value if value in (browse.ANY_ISSUE, browse.NO_ISSUE, *DETECTION_CODES) else None


def _clip_param(value: str | None) -> str | None:
    """The video list's ``clip`` filter, or ``None`` for anything unknown."""
    return value if value in browse.CLIP_FILTERS else None


# The video list's ``wanted`` filter's values, as the ``not_wanted`` flag they stand for.
WANTED_FILTERS = {"yes": False, "no": True}


def video_filters(get: Callable[[str], str | None]) -> browse.VideoFilters:
    """The video list's filters on the videos themselves, from query parameters; anything
    unknown is ignored."""
    return browse.VideoFilters(
        text=get("q") or None,
        clip=_clip_param(get("clip")),
        not_wanted=WANTED_FILTERS.get(get("wanted") or ""),
    )


def video_filter_params(filters: browse.VideoFilters) -> dict[str, object]:
    """Query parameters that reproduce ``filters``."""
    wanted = next((k for k, v in WANTED_FILTERS.items() if v == filters.not_wanted), None)
    return {
        "q": filters.text,
        "clip": filters.clip,
        "wanted": None if filters.not_wanted is None else wanted,
    }


# The ``fingerprint`` filter's values, as the ``provisional`` flag they stand for.
FINGERPRINT_FILTERS = {"complete": False, "provisional": True}


# The file list's ``assessment`` filter, with its labels.
ASSESSMENT_FILTERS = {**ASSESSMENT_LABELS, browse.IN_USE: "not superseded or rejected"}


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
        assessment=assessment if assessment in ASSESSMENT_FILTERS else None,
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


def video_list_title(clip: str | None, file_filter: str | None) -> str:
    """What the filtered list holds, for the filters the overview links to."""
    title = "Clips without a known source" if clip == browse.WITHOUT_SOURCE else "Videos"
    return f"{title} with files to compare" if file_filter == "to_compare" else title


def file_list_title(filters: browse.FileFilters) -> str:
    """What the filtered list holds, such as "Unidentified · Unreviewed"."""
    parts = []
    if filters.video == browse.UNIDENTIFIED_FILTER:
        parts.append("Unidentified")
    elif filters.video == browse.ASSIGNED:
        parts.append("Assigned")
    if filters.assessment:
        parts.append(ASSESSMENT_FILTERS[filters.assessment].capitalize())
    if filters.provisional is not None:
        parts.append("Provisional" if filters.provisional else "Complete fingerprint")
    return " · ".join(parts)
