"""Server-rendered browser catalog (Jinja templates, progressively enhanced with HTMX).

Form adapters build the same typed commands as the JSON API and run them through the same
services and receipts. Every state-changing form carries a CSRF token and an operation ID
generated when the form was rendered, so an uncertain resubmission is safe.
"""

import functools
import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar, Self, cast
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData

from videx_contracts.api import commands as c
from videx_contracts.api import previews as p
from videx_contracts.common import (
    ASSESSMENTS,
    CLIP_CLASSIFICATIONS,
    DERIVATION_TYPES,
    ORIGIN_KINDS,
    format_timestamp,
)
from videx_contracts.detections import (
    DETECTION_CODES,
    DETECTION_LABELS,
    Detection,
    describe,
    display_order,
)
from videx_contracts.wire import canonical_value
from videx_server.api.v1.common import validation_failure
from videx_server.auth import credentials as cred
from videx_server.db.models import File, Video
from videx_server.errors import ApiError, not_found
from videx_server.logs import auth_log, client_address
from videx_server.naming import titles
from videx_server.receipts import kinds
from videx_server.receipts.store import MutationOutcome
from videx_server.services import actions, browse, bulk, files, origins, pick, reads, videos
from videx_server.services import queries as q
from videx_server.services import serialize as s
from videx_server.services.context import Services
from videx_server.services.plans import envelope
from videx_server.version import server_version
from videx_server.web.session import (
    PREAUTH_COOKIE,
    SESSION_COOKIE,
    BrowserUser,
    cookie_secure,
    current_user,
    preauth_value,
    require_csrf,
    set_preauth_cookie,
    set_session_cookie,
)

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
router = APIRouter(include_in_schema=False)


# ---------------------------------------------------------------- template helpers


def _duration(value: int | None, *, millis: bool = True) -> str:
    """``h:mm:ss.mmm`` (or ``m:ss.mmm``); ``millis=False`` drops the fraction for tables."""
    if value is None:
        return "—"
    seconds, micros = divmod(value, 1_000_000)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    text = f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"
    return f"{text}.{micros // 1000:03d}" if millis else text


def _short_duration(value: int | None) -> str:
    return _duration(value, millis=False)


def _size(value: int | None) -> str:
    if value is None:
        return "—"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{value:,} B" if unit == "B" else f"{size:.2f} {unit} ({value:,} B)"
        size /= 1024
    return f"{value:,} B"


def _short_size(value: int | None) -> str:
    """Compact size for table cells; the exact byte count is on the file page."""
    if value is None:
        return "—"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024:
            return f"{value} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.2f} TiB"


def _bitrate(value: int | None) -> str:
    """Compact bitrate for table cells."""
    if not value:
        return "—"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f} Mbit/s"
    return f"{value / 1000:.0f} kbit/s"


def _timestamp(value: object) -> str:
    if isinstance(value, datetime):
        return format_timestamp(value).replace("T", " ")[:19] + " UTC"
    return str(value)


def _pretty(value: object) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True, default=str)


def _query_url(path: str, params: dict[str, object], **overrides: object) -> str:
    """``path`` with the current listing parameters, some replaced; empty values are dropped."""
    merged = {**params, **overrides}
    query = urlencode({k: v for k, v in merged.items() if v not in (None, "", False)})
    return f"{path}?{query}" if query else path


@functools.cache
def _static_url(path: str) -> str:
    """A static file's URL with a content hash, so browsers fetch it again after it changes."""
    digest = hashlib.sha256((HERE / "static" / path).read_bytes()).hexdigest()[:12]
    return f"/static/{path}?v={digest}"


def _issue(detection: Detection) -> str:
    """The sentence for a detected issue (docs/DESIGN.md "Detected issues")."""
    return describe(detection.code, detection.details)


def _with_flaw(flaws: str | None, sentence: str) -> str:
    """The flaws text with a detected issue's sentence added on its own line."""
    return f"{flaws.rstrip()}\n{sentence}" if flaws and flaws.strip() else sentence


# Clip classifications as the New video form words them.
CLIP_LABELS = {"unknown": "Unknown", "clip": "Clip", "not_clip": "Not a clip"}


def _clip_label(classification: str) -> str:
    return CLIP_LABELS.get(classification, classification)


_filters = cast(dict[str, object], templates.env.filters)
_filters.update(
    duration=_duration,
    short_duration=_short_duration,
    size=_size,
    short_size=_short_size,
    bitrate=_bitrate,
    ts=_timestamp,
    pretty=_pretty,
    issue=_issue,
    display_order=display_order,
    clip_label=_clip_label,
)
_globals = cast(dict[str, object], templates.env.globals)
_globals.update(
    ASSESSMENTS=ASSESSMENTS,
    DETECTION_CODES=DETECTION_CODES,
    DETECTION_LABELS=DETECTION_LABELS,
    CLIP_CLASSIFICATIONS=CLIP_CLASSIFICATIONS,
    DERIVATION_TYPES=DERIVATION_TYPES,
    ORIGIN_KINDS=ORIGIN_KINDS,
    PER_PAGE_CHOICES=browse.PER_PAGE_CHOICES,
    query_url=_query_url,
    static_url=_static_url,
    server_version=server_version,
)


def services_of(request: Request) -> Services:
    services: Services = request.app.state.services
    return services


class Form:
    """Typed access to submitted form fields."""

    def __init__(self, data: FormData) -> None:
        self._data = data

    def get(self, name: str) -> str | None:
        value = self._data.get(name)
        return value if isinstance(value, str) else None

    def text(self, name: str) -> str | None:
        """A text field where an empty value means null."""
        value = self.get(name)
        return value or None

    def all(self, name: str) -> list[str]:
        return [v for v in self._data.getlist(name) if isinstance(v, str)]

    def integer(self, name: str) -> int | None:
        value = (self.get(name) or "").strip()
        if not value:
            return None
        try:
            return int(value)
        except ValueError as exc:
            raise _field_error(name, "must be a whole number") from exc

    def reference(self, name: str) -> int | None:
        """A picker field: a record number, optionally prefixed and followed by its label."""
        value = (self.get(name) or "").strip()
        if not value:
            return None
        number = pick.leading_number(value)
        if number is None:
            raise _field_error(name, "choose a record from the suggestions or enter its number")
        return number

    def references(self, name: str) -> list[int]:
        """A multi-record picker field: numbers such as ``#12, #15`` separated by commas."""
        out: list[int] = []
        for raw in self.all(name):
            for token in re.split(r"[,\s]+", raw):
                if not token:
                    continue
                if not _REFERENCE_TOKEN.fullmatch(token):
                    raise _field_error(name, "must list record numbers, such as #12, #15")
                out.append(int(token.lstrip("#vV")))
        return out


_REFERENCE_TOKEN = re.compile(r"[#vV]?\d{1,18}")


def _field_error(name: str, message: str) -> ApiError:
    return ApiError(
        422,
        "validation_error",
        f"{name}: {message}",
        {"fields": [{"field": name, "code": "invalid", "message": message}]},
    )


async def read_form(request: Request) -> Form:
    data: FormData = await request.form()
    return Form(data)


def build[M: BaseModel](model: type[M], data: dict[str, Any]) -> M:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise validation_failure(exc) from exc


class SignInRequired(Exception):
    pass


def require_user(request: Request) -> BrowserUser:
    user = current_user(services_of(request), request)
    if user is None:
        raise SignInRequired
    return user


async def checked_form(request: Request) -> tuple[BrowserUser, Form]:
    user = await run_in_threadpool(require_user, request)
    form = await read_form(request)
    require_csrf(user, form.get("csrf_token"))
    return user, form


def render(
    request: Request,
    name: str,
    user: BrowserUser | None,
    context: dict[str, object] | None = None,
    status: int = 200,
) -> HTMLResponse:
    response: HTMLResponse = templates.TemplateResponse(
        request,
        name,
        {"user": user, "new_op": lambda: str(uuid.uuid4()), **(context or {})},
        status_code=status,
    )
    return response


def see_other(location: str) -> RedirectResponse:
    """A 303 to a path on this site (home if ``location`` would lead anywhere else)."""
    return RedirectResponse(local_path(location, "/"), status_code=303)


def local_path(value: str | None, default: str) -> str:
    """``value`` when it is a path on this site, else ``default``.

    Redirects and Back links take their target from form fields, so it must not lead
    off-site. Browsers read a backslash as a slash and drop tabs and newlines, and treat
    "//host" and "///host" as another host, so any of those, a scheme or a host is refused.
    """
    if not value or "\\" in value or any(ch < " " or ch == "\x7f" for ch in value):
        return default
    parts = urlsplit(value)
    if parts.scheme or parts.netloc or not value.startswith("/") or value.startswith("//"):
        return default
    return value


async def mutate(
    request: Request,
    kind: str,
    target: dict[str, int],
    command: c.Mutation,
    apply: Callable[[Session], BaseModel],
) -> MutationOutcome:
    services = services_of(request)
    return await run_in_threadpool(services.mutate, kind, target, command, apply)


def _op(form: Form) -> str:
    return form.get("operation_id") or ""


async def read[T](request: Request, fn: Callable[[Session], T]) -> T:
    services = services_of(request)

    def run() -> T:
        with services.database.read() as session:
            return fn(session)

    return await run_in_threadpool(run)


# ---------------------------------------------------------------- sign-in


@router.get("/sign-in")
async def sign_in_page(request: Request) -> Response:
    services = services_of(request)
    value = preauth_value(request) or cred.new_random_token()
    response = render(
        request,
        "sign_in.html",
        None,
        {"csrf_token": cred.preauth_csrf_token(services.settings.api_key, value)},
    )
    set_preauth_cookie(response, value, cookie_secure(services, request))
    return response


@router.post("/sign-in")
async def sign_in(request: Request) -> Response:
    services = services_of(request)
    form = await read_form(request)
    value = preauth_value(request)
    expected = cred.preauth_csrf_token(services.settings.api_key, value) if value else ""
    if not value or not cred.csrf_matches(expected, form.get("csrf_token") or ""):
        raise ApiError(403, "csrf_failed", "The sign-in form expired; reload it and try again.")
    if not cred.keys_match(form.get("api_key") or "", services.settings.api_key):
        auth_log.warning("Rejected browser sign-in from %s", client_address(request))
        return render(
            request,
            "sign_in.html",
            None,
            {"csrf_token": expected, "error": "The key is not valid."},
            status=401,
        )

    def create() -> str:
        with services.database.write() as session:
            return cred.create_session(session, services.settings.api_key, services.now())

    token = await run_in_threadpool(create)
    response = see_other("/")
    set_session_cookie(response, token, cookie_secure(services, request))
    response.delete_cookie(PREAUTH_COOKIE, path="/")
    return response


@router.post("/sign-out")
async def sign_out(request: Request) -> Response:
    services = services_of(request)
    form = await read_form(request)
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        expected = cred.session_csrf_token(services.settings.api_key, token)
        if not cred.csrf_matches(expected, form.get("csrf_token") or ""):
            raise ApiError(403, "csrf_failed", "The form expired; reload the page and try again.")

        def revoke() -> None:
            with services.database.write() as session:
                cred.revoke_session(session, token)

        await run_in_threadpool(revoke)
    response = see_other("/sign-in")
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# ---------------------------------------------------------------- videos


@router.get("/")
async def home(request: Request) -> Response:
    user = await run_in_threadpool(require_user, request)

    def load(session: Session) -> dict[str, object]:
        recent = browse.recent_unidentified(session)
        return {
            "counts": browse.attention_counts(session),
            "recent": recent,
            "names": q.first_filenames(session, (f.id for f in recent)),
        }

    return render(request, "home.html", user, await read(request, load))


def _listing_params(listing: browse.Listing, filters: dict[str, object]) -> dict[str, object]:
    """Query parameters that reproduce a listing, for sort headers and page links."""
    return {
        **filters,
        "sort": None if listing.sort == "id" else listing.sort,
        "dir": "desc" if listing.descending else None,
        "per_page": None if listing.per_page == browse.DEFAULT_PER_PAGE else listing.per_page,
    }


def _issue_param(value: str | None) -> str | None:
    """The ``issue`` filter: a detection code, ``any``, ``none``, or ``None`` for anything else."""
    return value if value in (browse.ANY_ISSUE, browse.NO_ISSUE, *DETECTION_CODES) else None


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
        filters = _file_filters(lambda name: get(_QUEUE_KEYS.get(name, name)))
        return cls(listing, replace(filters, video=browse.UNIDENTIFIED_FILTER))

    @property
    def sort_params(self) -> dict[str, object]:
        return {
            "sort": None if self.listing.sort == "id" else self.listing.sort,
            "dir": "desc" if self.listing.descending else None,
        }

    @property
    def params(self) -> dict[str, object]:
        """Query parameters (or hidden form fields) that carry the queue along."""
        filters = _file_filter_params(self.filters)
        return {
            "queue": self.NAME,
            **{_QUEUE_KEYS.get(k, k): v for k, v in filters.items() if k != "video"},
            **self.sort_params,
        }

    @property
    def list_url(self) -> str:
        """The list the queue goes through."""
        return _query_url("/files", {**_file_filter_params(self.filters), **self.sort_params})

    def position(self, session: Session, item_id: int) -> browse.QueuePosition:
        return browse.unidentified_queue(session, item_id, self.listing, self.filters)


def _clip_param(value: str | None) -> str | None:
    """The video list's ``clip`` filter, or ``None`` for anything unknown."""
    return value if value in browse.CLIP_FILTERS else None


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
        return cls(listing, get("q") or None, _clip_param(get("clip")))

    @property
    def params(self) -> dict[str, object]:
        """Query parameters (or hidden form fields) that carry the queue along."""
        return {
            "queue": self.NAME,
            "q": self.text,
            "clip": self.clip,
            "sort": None if self.listing.sort == "id" else self.listing.sort,
            "dir": "desc" if self.listing.descending else None,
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


async def assigned_target(request: Request, form: Form, file_id: int) -> str:
    """Back to the file, or in the review queue on to the next unidentified file."""
    queue = UnidentifiedQueue.parse(form.get)
    if queue is None:
        return f"/files/{file_id}"
    position = await read(request, lambda session: queue.position(session, file_id))
    target = position.next_id or file_id
    return _query_url(f"/files/{target}", queue.params, done=file_id)


async def after_assign(request: Request, form: Form, file_id: int) -> Response:
    return see_other(await assigned_target(request, form, file_id))


@router.get("/videos")
async def videos_page(request: Request) -> Response:
    user = await run_in_threadpool(require_user, request)
    params = request.query_params
    text = params.get("q") or None
    clip = _clip_param(params.get("clip"))
    file_filter = params.get("files") or None
    if file_filter not in browse.VIDEO_FILE_FILTERS:
        file_filter = None
    listing = browse.Listing.parse(
        browse.VIDEO_SORTS,
        params.get("sort"),
        params.get("dir"),
        params.get("page"),
        params.get("per_page"),
    )

    comparing = file_filter == "to_compare"

    def load(
        session: Session,
    ) -> tuple[
        browse.BrowsePage[Any],
        dict[int, dict[str, int]],
        dict[int, browse.FileGap],
        dict[int, browse.UnreviewedSize],
    ]:
        page = browse.browse_videos(
            session,
            listing,
            text=text,
            clip=clip,
            file_filter=file_filter,
        )
        ids = [v.id for v in page.items]
        gaps = browse.file_gaps(session, ids) if comparing else {}
        sizes = browse.unreviewed_sizes(session, ids) if comparing else {}
        return page, browse.assessment_counts(session, ids), gaps, sizes

    result, counts, gaps, sizes = await read(request, load)
    filters: dict[str, object] = {
        "q": text,
        "clip": clip,
        "files": file_filter,
    }
    return render(
        request,
        "videos.html",
        user,
        {
            "page": result,
            "counts": counts,
            "listing": listing,
            "params": _listing_params(listing, filters),
            "q": text,
            "clip": clip,
            "clip_filters": browse.CLIP_FILTERS,
            "without_source": browse.WITHOUT_SOURCE,
            "file_filter": file_filter,
            "file_filters": browse.VIDEO_FILE_FILTERS,
            "gaps": gaps,
            "unreviewed_sizes": sizes,
            "queue": CompareQueue(listing, text, clip).params if comparing else None,
        },
    )


@router.post("/videos")
async def video_create(request: Request) -> Response:
    _, form = await checked_form(request)
    command = build(
        c.VideoCreate,
        {
            "operation_id": _op(form),
            "name": form.get("name") or "",
            "notes": form.text("notes"),
            "clip_classification": form.get("clip_classification") or "unknown",
            "source_video_id": form.reference("source_video_id"),
        },
    )
    outcome = await mutate(
        request,
        kinds.VIDEO_CREATE,
        {},
        command,
        lambda session: videos.create_video(session, command),
    )
    return see_other(f"/videos/{outcome.result(c.VideoResult).video_id}")


# Columns of the comparison panel that are marked where a file has the highest value.
COMPARED = ("pixels", "bitrate", "size")
# An unreviewed file whose duration is further than this from every file it is compared with
# is flagged. Encodes and remuxes of the same cut agree to well within a second, so more
# usually means a truncated download, a different cut, or a frame-rate conversion. Stricter
# than the possible-match tolerance, which only asks whether two files are the same video.
DURATION_MISMATCH_US = 2_000_000


def _span(micros: int) -> str:
    """A duration difference for a sentence: ``5 s`` under a minute, else ``m:ss``."""
    seconds = round(micros / 1_000_000)
    return f"{seconds} s" if seconds < 60 else _short_duration(seconds * 1_000_000)


def _duration_mismatches(
    unreviewed: list[Any], watch: dict[int, list[int]], by_id: dict[int, Any]
) -> dict[int, str]:
    """For each unreviewed file whose known duration differs by more than
    ``DURATION_MISMATCH_US`` from every file it is watched beside, how it differs from the
    closest one. Files without a known duration on either side are not judged."""
    out: dict[int, str] = {}
    for f in unreviewed:
        mine = f.technical.duration_us
        others = [(g, d) for g in watch[f.id] if (d := by_id[g].technical.duration_us) is not None]
        if mine is None or not others:
            continue
        other, theirs = min(others, key=lambda pair: abs(mine - pair[1]))
        difference = mine - theirs
        if abs(difference) > DURATION_MISMATCH_US:
            way = "shorter" if difference < 0 else "longer"
            out[f.id] = f"{_span(abs(difference))} {way} than #{other}"
    return out


def _primary_mismatches(
    field: str, unreviewed: list[Any], watch: dict[int, list[int]], by_id: dict[int, Any]
) -> dict[int, str]:
    """For each unreviewed file whose known primary-video ``field`` (``video_codec`` or
    ``scan_type``) differs from that of every file it is watched beside, what those files have
    instead. Values are compared case-insensitively; files without a known value on either
    side are not judged."""

    def shown(f: Any) -> str | None:
        value: str | None = getattr(f.technical.primary_video, field)
        return value or None

    out: dict[int, str] = {}
    for f in unreviewed:
        mine = shown(f)
        others = [(g, v) for g in watch[f.id] if (v := shown(by_id[g])) is not None]
        if mine is None or not others or any(v.lower() == mine.lower() for _, v in others):
            continue
        out[f.id] = ", ".join(f"#{g} is {v}" for g, v in others)
    return out


def _comparison(session: Session, video_files: list[Any]) -> dict[str, object] | None:
    """Unreviewed files beside the accepted ones, or each other, for deciding which to keep.

    ``None`` unless the video has an unreviewed file and something to compare it with: an
    accepted file, or another unreviewed one. The unreviewed files come after the accepted ones,
    best first (``browse.best_first``). Each file's highest values among those shown are
    listed in ``best``; ties mark every file that shares the value, and a value nobody else has
    to compare with is not marked. ``mismatch`` says how an unreviewed file's duration differs
    from the files it is compared with, when it differs from all of them; ``codec_mismatch`` and
    ``scan_mismatch`` say what they have instead when its video codec or scan type matches
    none of theirs.
    """

    def values(f: Any) -> dict[str, int | None]:
        pv = f.technical.primary_video
        return {
            "pixels": pv.width * pv.height if pv.width and pv.height else None,
            "bitrate": f.technical.bitrate_bps,
            "size": f.fingerprint.byte_size,
        }

    by_file = {f.id: values(f) for f in video_files}
    accepted = [f for f in video_files if f.assessment in actions.ACCEPTED]
    # Best first, in the order the easy-call score ranks files.
    unreviewed = sorted(
        (f for f in video_files if f.assessment == "unreviewed"),
        key=lambda f: browse.best_first(by_file[f.id]["pixels"], by_file[f.id]["bitrate"], f.id),
    )
    if not unreviewed or len(accepted) + len(unreviewed) < 2:
        return None
    shown = [*accepted, *unreviewed]
    by_file = {f.id: by_file[f.id] for f in shown}
    best: dict[int, list[str]] = {f.id: [] for f in shown}
    for key in COMPARED:
        known = [x for v in by_file.values() if (x := v[key])]
        if len(known) < 2 or len(set(known)) < 2:
            continue
        top = max(known)
        for fid, v in by_file.items():
            if v[key] == top:
                best[fid].append(key)
    # Files each unreviewed one can be watched beside in the collector (docs/DESIGN.md
    # "Comparing local copies"): the accepted ones, or the other unreviewed ones if none is.
    watch = {f.id: [g.id for g in (accepted or unreviewed) if g.id != f.id] for f in unreviewed}
    by_id = {f.id: f for f in shown}
    return {
        "accepted": accepted,
        "unreviewed": unreviewed,
        "files": shown,
        "best": best,
        "watch": watch,
        "mismatch": _duration_mismatches(unreviewed, watch, by_id),
        "codec_mismatch": _primary_mismatches("video_codec", unreviewed, watch, by_id),
        "scan_mismatch": _primary_mismatches("scan_type", unreviewed, watch, by_id),
        "names": q.first_filenames(session, (f.id for f in shown)),
    }


def _int_param(value: str | None) -> int | None:
    try:
        return int(value or 0) or None
    except ValueError:
        return None


@router.get("/videos/{video_id}")
async def video_page(request: Request, video_id: int) -> Response:
    user = await run_in_threadpool(require_user, request)
    params = request.query_params
    queue = CompareQueue.parse(params.get)
    done_id = _int_param(params.get("done"))
    # Decisions made in the compare queue come back with ``advance``: once this video has no
    # files left to compare, go on to the next one. They also come back with ``at``, the sort
    # value the video had when the queue opened it, so a decision that changes it (such as its
    # easy-call score) does not move the video to another place in the queue.
    anchor = browse.Anchor.parse(params.get("at"))
    # The files table's own sort; ``sort`` and ``dir`` are the queue's.
    listing = browse.Listing.parse(
        browse.FILE_SORTS, params.get("files_sort"), params.get("files_dir"), None, None
    )
    if queue is not None and params.get("advance"):
        position = await read(request, lambda session: queue.position(session, video_id, anchor))
        if position.index is None and position.next_id is not None:
            return see_other(_query_url(f"/videos/{position.next_id}", queue.params, done=video_id))

    def load(session: Session) -> dict[str, object]:
        video = q.get_video(session, video_id)
        detail = s.video_detail(session, video)
        names = {
            video.id: video.name,
            **q.video_names(session, (comp.component_video_id for comp in detail.components)),
        }
        source = (
            None if video.source_video_id is None else q.get_video(session, video.source_video_id)
        )
        refs = reads.list_references(
            session, video_id, reads.PageRequest("references", {"video_id": video_id}, 200)
        )
        ref_names = q.video_names(
            session, (ref.owner_id for ref in refs.items if ref.kind != "assigned_file")
        )
        video_files = [s.file_summary(f) for f in files.files_of_video(session, video_id)]
        by_id = {f.id: f for f in video_files}
        return {
            "video": detail,
            "names": names,
            "source": source,
            "files": [by_id[i] for i in browse.video_file_order(session, video_id, listing)],
            "listing": listing,
            "files_sorted": "files_sort" in params or "files_dir" in params,
            # Warnings set on the files' origins (docs/DESIGN.md "Origin warnings").
            "flagged": q.origin_warnings_of_files(session, (f.id for f in video_files)),
            "compare": _comparison(session, video_files),
            "references": refs.items,
            "ref_names": ref_names,
            "queue": None if queue is None else queue.params,
            "position": None if queue is None else queue.position(session, video_id, anchor),
            "anchor": None if queue is None else anchor or queue.anchor(session, video_id),
            "done": None if done_id is None else session.get(Video, done_id),
        }

    context = await read(request, load)
    return render(request, "video.html", user, context)


@router.post("/videos/{video_id}/edit")
async def video_edit(request: Request, video_id: int) -> Response:
    _, form = await checked_form(request)
    data: dict[str, Any] = {
        "operation_id": _op(form),
        "expected_revision": form.integer("expected_revision"),
        "name": form.get("name") or "",
        "notes": form.text("notes"),
        "clip_classification": form.get("clip_classification"),
        "source_video_id": form.reference("source_video_id"),
    }
    command = build(c.VideoEdit, data)
    await mutate(
        request,
        kinds.VIDEO_EDIT,
        {"video_id": video_id},
        command,
        lambda session: videos.edit_video(session, video_id, command),
    )
    return see_other(f"/videos/{video_id}")


@router.post("/videos/{video_id}/components")
async def video_components(request: Request, video_id: int) -> Response:
    _, form = await checked_form(request)
    ids, targets, positions, notes = (
        form.all("component_id"),
        form.all("component_video_id"),
        form.all("position"),
        form.all("component_notes"),
    )
    entries: list[dict[str, Any]] = []
    for index, target in enumerate(targets):
        if not target.strip():
            continue
        component = pick.leading_number(target)
        try:
            if component is None:
                raise ValueError(target)
            entry: dict[str, Any] = {
                "component_video_id": component,
                "position": int(positions[index])
                if index < len(positions) and positions[index].strip()
                else index,
                "notes": (notes[index] or None) if index < len(notes) else None,
            }
            if index < len(ids) and ids[index].strip():
                entry["id"] = int(ids[index])
        except ValueError as exc:
            raise _field_error(
                "components", "video numbers and positions must be whole numbers"
            ) from exc
        entries.append(entry)
    command = build(
        c.VideoEdit,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "components": entries,
        },
    )
    await mutate(
        request,
        kinds.VIDEO_EDIT,
        {"video_id": video_id},
        command,
        lambda session: videos.edit_video(session, video_id, command),
    )
    return see_other(f"/videos/{video_id}")


@router.post("/videos/{video_id}/delete")
async def video_delete(request: Request, video_id: int) -> Response:
    _, form = await checked_form(request)
    command = build(
        c.DeleteCommand,
        {"operation_id": _op(form), "expected_revision": form.integer("expected_revision")},
    )
    await mutate(
        request,
        kinds.VIDEO_DELETE,
        {"video_id": video_id},
        command,
        lambda session: videos.delete_video(session, video_id, command),
    )
    return see_other("/videos")


# ---------------------------------------------------------------- origin associations


def _origin_input(form: Form) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": form.get("kind") or "", "value": form.get("value") or ""}
    if form.text("label") is not None:
        out["label"] = form.text("label")
    if form.text("notes") is not None:
        out["notes"] = form.text("notes")
    return out


@router.post("/files/{file_id}/origins")
async def origin_attach(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    command = build(
        c.FileOriginAttach,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "origin": _origin_input(form),
            "filenames": form.all("filenames"),
        },
    )
    services = services_of(request)
    await mutate(
        request,
        kinds.FILE_ORIGIN_ATTACH,
        {"file_id": file_id},
        command,
        lambda session: origins.attach(session, file_id, command, services.now()),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/origins/{origin_id}/edit")
async def origin_edit(request: Request, file_id: int, origin_id: int) -> Response:
    _, form = await checked_form(request)
    command = build(
        c.OriginEdit,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "label": form.text("label"),
            "notes": form.text("notes"),
        },
    )
    await mutate(
        request,
        kinds.FILE_ORIGIN_EDIT,
        {"file_id": file_id, "origin_id": origin_id},
        command,
        lambda session: origins.edit(session, file_id, origin_id, command),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/origins/{origin_id}/correct")
async def origin_correct(request: Request, file_id: int, origin_id: int) -> Response:
    _, form = await checked_form(request)
    command = build(
        c.OriginCorrect,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "destination": {"kind": form.get("kind") or "", "value": form.get("value") or ""},
            "label": form.text("label"),
            "notes": form.text("notes"),
        },
    )
    await mutate(
        request,
        kinds.FILE_ORIGIN_CORRECT,
        {"file_id": file_id, "origin_id": origin_id},
        command,
        lambda session: origins.correct(session, file_id, origin_id, command),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/origins/{origin_id}/filenames")
async def origin_filenames(request: Request, file_id: int, origin_id: int) -> Response:
    """Checkbox form: `linked` lists the links shown when rendered, `filenames` the checked ones."""
    _, form = await checked_form(request)
    linked, checked = form.all("linked"), form.all("filenames")
    command = build(
        c.OriginFilenames,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "add": [n for n in dict.fromkeys(checked) if n not in linked],
            "remove": [n for n in dict.fromkeys(linked) if n not in checked],
        },
    )
    await mutate(
        request,
        kinds.FILE_ORIGIN_FILENAMES,
        {"file_id": file_id, "origin_id": origin_id},
        command,
        lambda session: origins.change_filenames(session, file_id, origin_id, command),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/origins/{origin_id}/remove")
async def origin_remove(request: Request, file_id: int, origin_id: int) -> Response:
    _, form = await checked_form(request)
    command = build(
        c.OriginRemove,
        {"operation_id": _op(form), "expected_revision": form.integer("expected_revision")},
    )
    await mutate(
        request,
        kinds.FILE_ORIGIN_REMOVE,
        {"file_id": file_id, "origin_id": origin_id},
        command,
        lambda session: origins.remove(session, file_id, origin_id, command),
    )
    return see_other(f"/files/{file_id}")


# ---------------------------------------------------------------- files

# The ``fingerprint`` filter's values, as the ``provisional`` flag they stand for.
FINGERPRINT_FILTERS = {"complete": False, "provisional": True}

MATCH_REASONS = {
    "title_similarity": "similar to the video title",
    "filename_similarity": "similar to a known filename",
    "video_stream_match": "same video stream size, probably a remux",
    "duration_match": "same duration",
    "duration_similarity": "similar duration",
    "duration_mismatch": "very different duration",
    "partial_hash_match": "same hash as the provisional record",
    "size_match": "same size as the provisional record",
    "fingerprint_conflict": "hash or size contradicts the provisional record",
}


def _file_filters(get: Callable[[str], str | None]) -> browse.FileFilters:
    """The file list's filters from query parameters; anything unknown is ignored."""
    video: int | str | None = get("video") or None
    if video not in (browse.ASSIGNED, browse.UNIDENTIFIED_FILTER):
        number = _int_param(get("video"))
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


def _file_filter_params(filters: browse.FileFilters) -> dict[str, object]:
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


def _file_list_title(filters: browse.FileFilters) -> str:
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


@router.get("/files")
async def files_page(request: Request) -> Response:
    user = await run_in_threadpool(require_user, request)
    params = request.query_params
    filters = _file_filters(params.get)
    listing = browse.Listing.parse(
        browse.FILE_SORTS,
        params.get("sort"),
        params.get("dir"),
        params.get("page"),
        params.get("per_page"),
    )

    def load(session: Session) -> dict[str, object]:
        result = browse.browse_files(session, listing, filters)
        ids = [f.id for f in result.items]
        video = session.get(Video, filters.video) if isinstance(filters.video, int) else None
        return {
            "page": result,
            "names": q.first_filenames(session, ids),
            "parents": q.parent_ids_by_file(session, ids),
            "video_names": q.video_names(session, (f.video_id for f in result.items)),
            "video": video,
            "rejected_unidentified": browse.rejected_unidentified_count(session, filters)
            if filters.hides_rejected
            else 0,
        }

    context = await read(request, load)
    filter_params = _file_filter_params(filters)
    return render(
        request,
        "files.html",
        user,
        {
            "title": _file_list_title(filters),
            "filters": filters,
            "filter_params": filter_params,
            "fingerprint": filter_params["fingerprint"],
            "checks_filters": browse.CHECKS_FILTERS,
            "listing": listing,
            "params": _listing_params(listing, filter_params),
            "queue": UnidentifiedQueue(listing, filters).params if filters.queues else None,
            **context,
        },
    )


@router.post("/files")
async def file_create(request: Request) -> Response:
    _, form = await checked_form(request)
    full_hash = form.text("full_hash")
    data: dict[str, Any] = {
        "operation_id": _op(form),
        "video_id": form.reference("video_id"),
        "fingerprint": {
            "hash_algorithm": "blake3" if full_hash else None,
            "full_hash": full_hash,
            "byte_size": form.integer("byte_size"),
        },
        "assessment": form.get("assessment") or "unreviewed",
        "notes": form.text("notes"),
        "flaws": form.text("flaws"),
        "filenames": [n for n in (form.get("filenames") or "").splitlines() if n],
    }
    if form.text("origin_value"):
        data["origins"] = [
            {"kind": form.get("origin_kind") or "website", "value": form.get("origin_value")}
        ]
    command = build(c.FileCreate, data)
    services = services_of(request)
    outcome = await mutate(
        request,
        kinds.FILE_CREATE,
        {},
        command,
        lambda session: files.create_file(session, command, services.now()),
    )
    return see_other(f"/files/{outcome.result(c.FileResult).file_id}")


@router.get("/files/{file_id}")
async def file_page(request: Request, file_id: int) -> Response:
    user = await run_in_threadpool(require_user, request)
    queue = UnidentifiedQueue.parse(request.query_params.get)
    done_id = _int_param(request.query_params.get("done"))

    def load(session: Session) -> dict[str, object]:
        file = q.get_file(session, file_id)
        done = None if done_id is None else session.get(File, done_id)
        detail = s.file_detail(session, file)
        parents = [
            s.file_detail(session, q.get_file(session, pid)) for pid in detail.parent_file_ids
        ]
        children = [
            s.file_summary(q.get_file(session, cid)) for cid in q.child_ids_of(session, file_id)
        ]
        siblings: list[File] = (
            []
            if file.video_id is None
            else [f for f in files.files_of_video(session, file.video_id) if f.id != file.id]
        )
        matches: list[dict[str, object]] = []
        new_video_name = plain_video_name = ""
        if file.video_id is None:
            suggestions = reads.suggest_for_file(session, file)
            suggested_videos = [x.id for x in suggestions if x.kind == "video"]
            suggested_files = [x.id for x in suggestions if x.kind != "video"]
            video_names = q.video_names(session, suggested_videos)
            counts = q.file_counts(session, suggested_videos)
            # Files of each suggested video to watch this one beside in the collector
            # (docs/DESIGN.md "Comparing local copies"): its accepted ones, or its unreviewed
            # ones. Rejected and superseded files are often deleted, so they are never offered.
            watch = q.files_to_watch(session, suggested_videos, actions.ACCEPTED, ["unreviewed"])
            # The decisions offered beside Assign: replace an accepted file, or, when there is
            # none, keep this one and reject the unreviewed ones it was watched beside.
            reviewable = q.files_with_assessments(
                session, suggested_videos, [*actions.ACCEPTED, "unreviewed"]
            )
            file_names = q.first_filenames(session, suggested_files)
            for suggestion in suggestions:
                if suggestion.kind == "video":
                    ref, label = f"v{suggestion.id}", video_names[suggestion.id]
                    count = counts[suggestion.id]
                    extra = f"{count} file{'s' if count != 1 else ''}"
                else:
                    ref, label = f"#{suggestion.id}", file_names[suggestion.id]
                    extra = "provisional record"
                matches.append(
                    {
                        "kind": suggestion.kind,
                        "id": suggestion.id,
                        "ref": ref,
                        "label": label,
                        "extra": extra,
                        "score": round(suggestion.score * 100),
                        "watch": watch.get(suggestion.id, []) if suggestion.kind == "video" else [],
                        "accepted": [
                            i
                            for i, a, _ in reviewable.get(suggestion.id, [])
                            if a in actions.ACCEPTED
                        ],
                        "unreviewed": [
                            f"{i}:{r}"
                            for i, a, r in reviewable.get(suggestion.id, [])
                            if a == "unreviewed"
                        ],
                        "conflict": "fingerprint_conflict" in suggestion.reasons,
                        "reasons": [MATCH_REASONS.get(x, x) for x in suggestion.reasons],
                    }
                )
            names = q.filenames_of(session, file.id)
            if names:
                new_video_name = titles.suggested_title(names[0])
                plain_video_name = titles.plain_title(names[0])
        return {
            "queue": None if queue is None else queue.params,
            "queue_list_url": None if queue is None else queue.list_url,
            "position": None if queue is None else queue.position(session, file_id),
            # The note for a file just assigned from the queue, while it is still assigned.
            "done": None
            if done is None or done.video_id is None
            else {"file": done, "video": q.get_video(session, done.video_id)},
            "matches": matches,
            "new_video_name": new_video_name,
            "plain_video_name": plain_video_name,
            "file": detail,
            "video": None if file.video_id is None else q.get_video(session, file.video_id),
            "parents": parents,
            "children": children,
            "siblings": [s.file_summary(f) for f in siblings],
            "sibling_names": q.first_filenames(session, (f.id for f in siblings)),
            "events": [s.rename_event(e) for e in q.rename_events_of(session, file_id)],
            "flagged": q.origin_warnings_of_files(session, [file_id])[file_id],
        }

    context = await read(request, load)
    return render(request, "file.html", user, context)


@router.post("/files/{file_id}/assign")
async def file_assign(request: Request, file_id: int) -> Response:
    """Assign an unidentified file to an existing video (a one-field file edit)."""
    _, form = await checked_form(request)
    command = _assign_command(form)
    await mutate(
        request,
        kinds.FILE_EDIT,
        {"file_id": file_id},
        command,
        lambda session: files.edit_file(session, file_id, command),
    )
    return await after_assign(request, form, file_id)


def _assign_command(form: Form) -> c.FileEdit:
    video_id = form.reference("video_id")
    if video_id is None:
        raise _field_error("video_id", "is required")
    return build(
        c.FileEdit,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "video_id": video_id,
        },
    )


@router.post("/files/{file_id}/assign-decide")
async def file_assign_decide(request: Request, file_id: int) -> Response:
    """Assign a file and keep or reject it at once, after watching it beside the video's files.

    Keeping it can also reject the video's other unreviewed files (none of them accepted).
    """
    _, form = await checked_form(request)
    command = build(
        bulk.AssignAndDecide,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "video_id": form.reference("video_id"),
            "assessment": form.get("assessment"),
            "reject": _bulk_files(form, "reject") if form.all("reject") else [],
        },
    )
    await mutate(
        request,
        kinds.WEB_ASSIGN_DECIDE,
        {"file_id": file_id},
        command,
        lambda session: bulk.assign_and_decide(session, file_id, command),
    )
    return await after_assign(request, form, file_id)


@router.post("/files/{file_id}/assign-replace")
async def file_assign_replace(request: Request, file_id: int) -> Response:
    """Assign a file, then preview replacing one of the video's accepted files with it.

    The assignment is saved like a plain one; the replacement waits for confirmation in the
    preview, as Replace with always does (it may also change the old file's direct source).
    Cancelling leaves the file assigned and unreviewed.
    """
    user, form = await checked_form(request)
    old_file_id = form.integer("old_file_id")
    if old_file_id is None:
        raise _field_error("old_file_id", "is required")
    command = _assign_command(form)
    await mutate(
        request,
        kinds.FILE_EDIT,
        {"file_id": file_id},
        command,
        lambda session: files.edit_file(session, file_id, command),
    )
    queue = UnidentifiedQueue.parse(form.get)
    back = await assigned_target(request, form, file_id)
    parameters = {"old_file_id": old_file_id, "replacement_file_id": file_id}
    fields = [("action", "replace"), ("file_id", str(old_file_id))]
    fields += [("replacement_file_id", str(file_id)), ("back", back)]
    return await preview_page(
        request,
        user,
        "replace",
        parameters,
        [],
        back=back,
        cancel=_query_url(f"/files/{file_id}", queue.params if queue else {}),
        form_fields=fields,
    )


@router.post("/videos/{video_id}/files/{file_id}/unassign")
async def file_unassign(request: Request, video_id: int, file_id: int) -> Response:
    """Detach a file from its video (a one-field file edit clearing ``video_id``)."""
    _, form = await checked_form(request)
    command = build(
        c.FileEdit,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "video_id": None,
        },
    )
    await mutate(
        request,
        kinds.FILE_EDIT,
        {"file_id": file_id},
        command,
        lambda session: files.edit_file(session, file_id, command),
    )
    return see_other(local_path(form.get("back"), f"/videos/{video_id}"))


@router.post("/files/{file_id}/assign-new")
async def file_assign_new(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    command = build(
        bulk.AssignNewVideo,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "name": form.get("name") or "",
        },
    )
    await mutate(
        request,
        kinds.WEB_ASSIGN_NEW_VIDEO,
        {"file_id": file_id},
        command,
        lambda session: bulk.assign_new_video(session, file_id, command),
    )
    return await after_assign(request, form, file_id)


@router.post("/files/{file_id}/edit")
async def file_edit(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    width, height = form.integer("width"), form.integer("height")
    data: dict[str, Any] = {
        "operation_id": _op(form),
        "expected_revision": form.integer("expected_revision"),
        "video_id": form.reference("video_id"),
        "derivation_type": form.text("derivation_type"),
        "parent_file_ids": form.references("parent_file_ids"),
        "notes": form.text("notes"),
        "flaws": form.text("flaws"),
        "technical": {
            "duration_us": form.integer("duration_us"),
            "container": form.text("container"),
            "bitrate_bps": form.integer("bitrate_bps"),
            "primary_video": {
                "video_codec": form.text("video_codec"),
                "width": width,
                "height": height,
                "scan_type": form.text("scan_type"),
            },
        },
    }
    if form.get("provisional") == "1":
        full_hash = form.text("full_hash")
        data["fingerprint"] = {
            "hash_algorithm": "blake3" if full_hash else None,
            "full_hash": full_hash,
            "byte_size": form.integer("byte_size"),
        }
    command = build(c.FileEdit, data)
    await mutate(
        request,
        kinds.FILE_EDIT,
        {"file_id": file_id},
        command,
        lambda session: files.edit_file(session, file_id, command),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/assessment")
async def file_assessment(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    command = build(
        c.AssessmentSet,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "assessment": form.get("assessment"),
        },
    )
    await mutate(
        request,
        kinds.FILE_ASSESSMENT_SET,
        {"file_id": file_id},
        command,
        lambda session: files.set_assessment(session, file_id, command),
    )
    return see_other(local_path(form.get("back"), f"/files/{file_id}"))


@router.post("/files/{file_id}/detections")
async def file_detection(request: Request, file_id: int) -> Response:
    """Dismiss, or restore, one detected issue."""
    _, form = await checked_form(request)
    command = build(
        c.DetectionDismissal,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "code": form.get("code"),
            "dismissed": form.get("dismissed") == "1",
        },
    )
    await mutate(
        request,
        kinds.FILE_DETECTION_DISMISS,
        {"file_id": file_id},
        command,
        lambda session: files.set_detection_dismissed(session, file_id, command),
    )
    return see_other(f"/files/{file_id}#issues")


@router.post("/files/{file_id}/detections/copy")
async def file_detection_copy(request: Request, file_id: int) -> Response:
    """Copy to flaws: add a detected issue's sentence to the file's flaws, nothing else.

    The text is built from the flaws as read now; the submitted revision makes the edit fail
    if the file changed since the page showed it."""
    _, form = await checked_form(request)
    code = form.get("code")

    def load(session: Session) -> str:
        file = s.file_summary(q.get_file(session, file_id))
        detection = next((d for d in file.detections if d.code == code), None)
        if detection is None:
            raise not_found("detection", code or "")
        return _with_flaw(file.flaws, _issue(detection))

    flaws = await read(request, load)
    command = build(
        c.FileEdit,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "flaws": flaws,
        },
    )
    await mutate(
        request,
        kinds.FILE_EDIT,
        {"file_id": file_id},
        command,
        lambda session: files.edit_file(session, file_id, command),
    )
    return see_other(f"/files/{file_id}#issues")


@router.post("/files/{file_id}/filenames")
async def file_filenames(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    names = [n for n in (form.get("filenames") or "").splitlines() if n]
    command = build(
        c.FilenamesAdd,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "filenames": names,
        },
    )
    await mutate(
        request,
        kinds.FILE_FILENAMES_ADD,
        {"file_id": file_id},
        command,
        lambda session: files.add_filenames(session, file_id, command),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/delete")
async def file_delete(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    command = build(
        c.DeleteCommand,
        {"operation_id": _op(form), "expected_revision": form.integer("expected_revision")},
    )
    await mutate(
        request,
        kinds.FILE_DELETE,
        {"file_id": file_id},
        command,
        lambda session: files.delete_file(session, file_id, command),
    )
    return see_other("/files")


# ---------------------------------------------------------------- bulk file changes


def _bulk_files(form: Form, field: str = "file") -> list[dict[str, int]]:
    """Checked rows carry ``id:revision`` so a file changed since the list rendered is caught."""
    out: list[dict[str, int]] = []
    for value in dict.fromkeys(form.all(field)):
        file_id, _, revision = value.partition(":")
        try:
            out.append({"file_id": int(file_id), "expected_revision": int(revision)})
        except ValueError as exc:
            raise _field_error(field, "is not a listed file") from exc
    if not out:
        raise _field_error(field, "select at least one file")
    return out


@router.post("/files/bulk")
async def files_bulk(request: Request) -> Response:
    _, form = await checked_form(request)
    action = form.get("bulk_action") or ""
    data: dict[str, Any] = {
        "operation_id": _op(form),
        "action": action,
        "files": _bulk_files(form),
    }
    match action:
        case "assign":
            video_id = form.reference("video_id")
            if video_id is None:
                raise _field_error("video_id", "choose the video to assign")
            data["video_id"] = video_id
        case "assign_new":
            data["name"] = form.get("name") or ""
        case "assess":
            data["assessment"] = form.get("assessment")
        case _:
            raise _field_error("bulk_action", "unknown action")
    command = build(bulk.BulkFiles, data)
    outcome = await mutate(
        request,
        kinds.WEB_FILES_BULK,
        {},
        command,
        lambda session: bulk.change_files(session, command),
    )
    created = outcome.result(bulk.BulkFilesResult).video_id
    if command.action == "assign_new" and created is not None:
        return see_other(f"/videos/{created}")
    return see_other(local_path(form.get("back"), "/files"))


@router.post("/videos/{video_id}/keep")
async def video_keep_one(request: Request, video_id: int) -> Response:
    _, form = await checked_form(request)
    keep = _bulk_files(form, "keep")
    reject = [f for f in _bulk_files(form, "reject") if f["file_id"] != keep[0]["file_id"]]
    if len(keep) != 1:
        raise _field_error("keep", "choose one file to keep")
    command = build(bulk.KeepOne, {"operation_id": _op(form), "keep": keep[0], "reject": reject})
    await mutate(
        request,
        kinds.WEB_KEEP_ONE,
        {"video_id": video_id},
        command,
        lambda session: bulk.keep_one(session, video_id, command),
    )
    return see_other(local_path(form.get("back"), f"/videos/{video_id}"))


# ---------------------------------------------------------------- record pickers


@router.get("/pick/{kind}")
async def picker(request: Request, kind: str) -> Response:
    """Suggestions for a picker field, as an HTML fragment for htmx."""
    await run_in_threadpool(require_user, request)
    field = request.query_params.get("field") or ""
    text = request.query_params.get(field) or ""
    if kind == "videos":
        search = pick.videos
    elif kind == "files":
        search = pick.files
    else:
        raise ApiError(404, "not_found", "Unknown picker.")
    multiple = request.query_params.get("multiple") == "1"
    if multiple:  # A field listing several records: search only the entry being typed.
        text = text.rsplit(",", 1)[-1]
    choices = await read(request, lambda session: search(session, text))
    return render(
        request,
        "_picks.html",
        None,
        {"choices": choices, "multiple": multiple, "searched": bool(text.strip())},
    )


# ---------------------------------------------------------------- origins


@router.get("/origins")
async def origins_page(request: Request) -> Response:
    user = await run_in_threadpool(require_user, request)
    params = request.query_params
    text = params.get("q") or None
    kind = params.get("kind") or None
    if kind not in (None, *ORIGIN_KINDS):
        kind = None
    assessment = params.get("assessment") or None
    if assessment not in (None, *ASSESSMENTS):
        assessment = None
    warned = params.get("warned") == "1"
    listing = browse.Listing.parse(
        browse.ORIGIN_SORTS,
        params.get("sort"),
        params.get("dir"),
        params.get("page"),
        params.get("per_page"),
    )
    result = await read(
        request,
        lambda session: browse.browse_origins(
            session, listing, text=text, kind=kind, assessment=assessment, warned=warned
        ),
    )
    filters: dict[str, object] = {
        "q": text,
        "kind": kind,
        "assessment": assessment,
        "warned": "1" if warned else None,
    }
    return render(
        request,
        "origins.html",
        user,
        {
            "page": result,
            "listing": listing,
            "params": _listing_params(listing, filters),
            "q": text,
            "kind": kind,
            "assessment": assessment,
            "warned": warned,
        },
    )


@router.get("/origins/{origin_id}")
async def origin_page(request: Request, origin_id: int) -> Response:
    user = await run_in_threadpool(require_user, request)
    params = request.query_params
    sort = params.get("sort")
    if sort in browse.ORIGIN_FILE_SORTS:
        listing = browse.Listing(sort=sort, descending=params.get("dir") == "desc")
    else:  # The latest files first.
        listing = browse.Listing(sort="added", descending=True)
    origin, warning, uses = await read(
        request, lambda session: browse.origin_detail(session, origin_id, listing)
    )
    return render(
        request,
        "origin.html",
        user,
        {"origin": origin, "warning": warning, "uses": uses, "listing": listing},
    )


@router.post("/origins/{origin_id}/warning")
async def origin_warning(request: Request, origin_id: int) -> Response:
    """Set, change, or clear the warning shown with every file from this origin."""
    _, form = await checked_form(request)
    command = build(
        origins.OriginWarningEdit,
        {
            "operation_id": _op(form),
            "warning": form.text("warning"),
            "expected": form.text("expected"),
        },
    )
    services = services_of(request)
    await mutate(
        request,
        kinds.WEB_ORIGIN_WARNING,
        {"origin_id": origin_id},
        command,
        lambda session: origins.set_warning(session, origin_id, command, services.now()),
    )
    return see_other(f"/origins/{origin_id}")


# ---------------------------------------------------------------- confirmed actions

_ACTION_ADAPTER: TypeAdapter[p.ActionPreviewRequest] = TypeAdapter(p.ActionPreviewRequest)


def _action_parameters(form: Form) -> tuple[str, dict[str, Any]]:
    action = form.get("action") or ""
    file_id = form.integer("file_id")
    match action:
        case "replace":
            return action, {
                "old_file_id": file_id,
                "replacement_file_id": form.integer("replacement_file_id"),
            }
        case "keep_encode_supersede_source":
            return action, {"file_id": file_id}
        case "correct_fingerprint" | "complete_fingerprint":
            confirm = (
                "same_bytes_confirmed" if action == "correct_fingerprint" else "same_file_confirmed"
            )
            return action, {
                "file_id": file_id,
                "fingerprint": {
                    "hash_algorithm": "blake3",
                    "full_hash": (form.get("full_hash") or "").strip(),
                    "byte_size": form.integer("byte_size"),
                },
                confirm: form.get("confirmed") == "1",
            }
        case "merge_provisional":
            return action, {
                "provisional_file_id": file_id,
                "survivor_file_id": form.reference("survivor_file_id"),
                "same_file_confirmed": form.get("confirmed") == "1",
            }
        case "merge_video":
            return action, {
                "duplicate_video_id": form.integer("video_id"),
                "survivor_video_id": form.reference("survivor_video_id"),
                "same_video_confirmed": form.get("confirmed") == "1",
            }
        case _:
            raise _field_error("action", "unknown action")


def _resolutions(form: Form) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key in form.all("conflict_key"):
        choice = form.get(f"choice:{key}")
        if not choice:
            continue
        entry: dict[str, Any] = {"key": key, "choice": choice}
        if choice == "value":
            raw = form.get(f"value:{key}") or "null"
            try:
                entry["value"] = json.loads(raw)
            except ValueError as exc:
                raise _field_error(key, "enter the value as JSON") from exc
        out.append(entry)
    return out


async def preview_page(
    request: Request,
    user: BrowserUser,
    action: str,
    parameters: dict[str, Any],
    resolutions: list[dict[str, Any]],
    *,
    back: str,
    cancel: str,
    form_fields: list[tuple[str, str]],
) -> Response:
    """The review page of a confirmed action; ``form_fields`` rebuild it with chosen values."""
    try:
        body = _ACTION_ADAPTER.validate_python(
            {"action": action, "parameters": parameters, "resolutions": resolutions},
            strict=False,
        )
    except ValidationError as exc:
        raise validation_failure(exc) from exc
    actions.no_resolutions_expected(body)
    services = services_of(request)
    now = services.now()
    plan = await read(request, lambda session: actions.plan_action(session, body, services.now))
    preview = envelope(
        services.signer,
        plan,
        now,
        actions.request_parameters(body),
        [canonical_value(r) for r in body.resolutions],
    )
    return render(
        request,
        "preview.html",
        user,
        {"preview": preview, "back": back, "cancel": cancel, "form_fields": form_fields},
    )


@router.post("/actions/preview")
async def action_preview(request: Request) -> Response:
    user, form = await checked_form(request)
    action, parameters = _action_parameters(form)
    back = local_path(form.get("back"), "/files")
    return await preview_page(
        request,
        user,
        action,
        parameters,
        _resolutions(form),
        back=back,
        cancel=back,
        form_fields=[
            (k, v)
            for k, v in form_items(form)
            if k not in ("csrf_token", "operation_id")
            and not k.startswith(("choice:", "value:", "conflict_key"))
        ],
    )


def form_items(form: Form) -> list[tuple[str, str]]:
    return [(k, v) for k, v in form._data.multi_items() if isinstance(v, str)]  # pyrefly: ignore[protected-access]


@router.post("/actions/commit")
async def action_commit(request: Request) -> Response:
    _, form = await checked_form(request)
    command = build(
        p.ActionCommit,
        {"operation_id": _op(form), "preview_token": form.get("preview_token") or ""},
    )
    services = services_of(request)
    action, outcome = await run_in_threadpool(actions.commit_action, services, command)
    if action == "merge_video":
        # The page the merge started from belonged to the removed video.
        return see_other(f"/videos/{outcome.result(p.VideoMergeResult).survivor_video_id}")
    return see_other(local_path(form.get("back"), "/files"))


# ---------------------------------------------------------------- errors and installation


def html_error(request: Request, error: ApiError) -> Response:
    user = current_user(services_of(request), request)
    return render(request, "error.html", user, {"error": error}, status=error.status)


def install_web(app: FastAPI) -> None:
    async def on_sign_in_required(request: Request, exc: Exception) -> Response:
        del request, exc
        return see_other("/sign-in")

    app.add_exception_handler(SignInRequired, on_sign_in_required)
    app.state.html_error = html_error
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.include_router(router)
