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
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Self, cast, override
from urllib.parse import urlencode

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, JsonValue, TypeAdapter, ValidationError
from sqlalchemy import SQLColumnExpression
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
    Assessment,
    Contract,
    Id,
    NonBlank,
    Revision,
    format_timestamp,
)
from videx_contracts.wire import canonical_value
from videx_server.api.v1.common import validation_failure
from videx_server.auth import credentials as cred
from videx_server.db.models import File, Video
from videx_server.errors import ApiError, invalid_state
from videx_server.logs import auth_log, client_address
from videx_server.previews.tokens import peek_payload
from videx_server.receipts.store import command_digest, run_mutation
from videx_server.services import actions, browse, files, origins, pick, reads, videos
from videx_server.services import queries as q
from videx_server.services import serialize as s
from videx_server.services.context import Services
from videx_server.services.plans import Plan, commit, envelope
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


_filters = cast(dict[str, object], templates.env.filters)
_filters.update(
    duration=_duration,
    short_duration=_short_duration,
    size=_size,
    short_size=_short_size,
    bitrate=_bitrate,
    ts=_timestamp,
    pretty=_pretty,
)
_globals = cast(dict[str, object], templates.env.globals)
_globals.update(
    ASSESSMENTS=ASSESSMENTS,
    CLIP_CLASSIFICATIONS=CLIP_CLASSIFICATIONS,
    DERIVATION_TYPES=DERIVATION_TYPES,
    ORIGIN_KINDS=ORIGIN_KINDS,
    PER_PAGE_CHOICES=browse.PER_PAGE_CHOICES,
    query_url=_query_url,
    static_url=_static_url,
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
    return RedirectResponse(location, status_code=303)


def safe_back(value: str | None, default: str) -> str:
    if value and value.startswith("/") and not value.startswith("//"):
        return value
    return default


async def mutate(
    request: Request,
    kind: str,
    target: dict[str, int],
    command: c.Mutation,
    apply: Callable[[Session], JsonValue],
) -> JsonValue:
    services = services_of(request)
    digest = command_digest(kind, target, command)
    outcome = await run_in_threadpool(
        lambda: run_mutation(
            services.database,
            operation_id=command.operation_id,
            kind=kind,
            digest=digest,
            apply=apply,
        )
    )
    return outcome.acknowledgment["result"]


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
            "names": {f.id: (q.filenames_of(session, f.id) or [""])[0] for f in recent},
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


# Review queues: a page opened from a list to go through one by one carries that list's
# search and sort, so a decision can move on to the item that followed it.
@dataclass(frozen=True, slots=True)
class Queue:
    """The unidentified files queue: assigning a file moves on to the next."""

    NAME: ClassVar[str] = "unidentified"
    SORTS: ClassVar[dict[str, SQLColumnExpression[Any]]] = browse.FILE_SORTS
    listing: browse.Listing
    text: str | None

    @classmethod
    def parse(cls, get: Callable[[str], str | None]) -> Self | None:
        if get("queue") != cls.NAME:
            return None
        listing = browse.Listing.parse(cls.SORTS, get("sort"), get("dir"), None, None)
        return cls(listing, get("q") or None)

    @property
    def params(self) -> dict[str, object]:
        """Query parameters (or hidden form fields) that carry the queue along."""
        return {
            "queue": self.NAME,
            "q": self.text,
            "sort": None if self.listing.sort == "id" else self.listing.sort,
            "dir": "desc" if self.listing.descending else None,
        }

    def position(self, session: Session, item_id: int) -> browse.QueuePosition:
        return browse.unidentified_queue(session, item_id, self.listing, self.text)


@dataclass(frozen=True, slots=True)
class CompareQueue(Queue):
    """Videos with files to compare: once a video has none left, it moves on to the next."""

    NAME: ClassVar[str] = "compare"
    SORTS: ClassVar[dict[str, SQLColumnExpression[Any]]] = browse.VIDEO_SORTS

    @override
    def position(self, session: Session, item_id: int) -> browse.QueuePosition:
        return browse.compare_queue(session, item_id, self.listing, self.text)


async def after_assign(request: Request, form: Form, file_id: int) -> Response:
    """Back to the file, or in the review queue on to the next unidentified file."""
    queue = Queue.parse(form.get)
    if queue is None:
        return see_other(f"/files/{file_id}")
    position = await read(request, lambda session: queue.position(session, file_id))
    target = position.next_id or file_id
    return see_other(_query_url(f"/files/{target}", queue.params, done=file_id))


@router.get("/videos")
async def videos_page(request: Request) -> Response:
    user = await run_in_threadpool(require_user, request)
    params = request.query_params
    text = params.get("q") or None
    classification = params.get("clip_classification") or None
    if classification not in (None, *CLIP_CLASSIFICATIONS):
        classification = None
    missing = params.get("source_missing") == "true" or None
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

    def load(session: Session) -> tuple[browse.BrowsePage[Any], dict[int, dict[str, int]]]:
        page = browse.browse_videos(
            session,
            listing,
            text=text,
            clip_classification=classification,
            source_missing=missing,
            file_filter=file_filter,
        )
        return page, browse.assessment_counts(session, [v.id for v in page.items])

    result, counts = await read(request, load)
    filters: dict[str, object] = {
        "q": text,
        "clip_classification": classification,
        "source_missing": "true" if missing else None,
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
            "clip_classification": classification,
            "source_missing": missing,
            "file_filter": file_filter,
            "file_filters": browse.VIDEO_FILE_FILTERS,
            "queue": CompareQueue(listing, text).params if file_filter == "to_compare" else None,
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
    result = await mutate(
        request,
        "video.create.v1",
        {},
        command,
        lambda session: videos.create_video(session, command),
    )
    assert isinstance(result, dict)
    return see_other(f"/videos/{result['video_id']}")


# Columns of the comparison panel that are marked where a file has the highest value.
COMPARED = ("pixels", "bitrate", "size")


def _comparison(session: Session, video_files: list[Any]) -> dict[str, object] | None:
    """Unreviewed files beside the accepted ones, or each other, for deciding which to keep.

    ``None`` unless the video has an unreviewed file and something to compare it with: an
    accepted file, or another unreviewed one. Each file's highest values among those shown are
    listed in ``best``; ties mark every file that shares the value, and a value nobody else has
    to compare with is not marked.
    """
    accepted = [f for f in video_files if f.assessment in actions.ACCEPTED]
    unreviewed = [f for f in video_files if f.assessment == "unreviewed"]
    if not unreviewed or len(accepted) + len(unreviewed) < 2:
        return None
    shown = [*accepted, *unreviewed]

    def values(f: Any) -> dict[str, int | None]:
        pv = f.technical.primary_video
        return {
            "pixels": pv.width * pv.height if pv.width and pv.height else None,
            "bitrate": f.technical.bitrate_bps,
            "size": f.fingerprint.byte_size,
        }

    by_file = {f.id: values(f) for f in shown}
    best: dict[int, list[str]] = {f.id: [] for f in shown}
    for key in COMPARED:
        known = [x for v in by_file.values() if (x := v[key])]
        if len(known) < 2 or len(set(known)) < 2:
            continue
        top = max(known)
        for fid, v in by_file.items():
            if v[key] == top:
                best[fid].append(key)
    return {
        "accepted": accepted,
        "unreviewed": unreviewed,
        "files": shown,
        "best": best,
        "names": {f.id: (q.filenames_of(session, f.id) or [""])[0] for f in shown},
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
    # files left to compare, go on to the next one.
    if queue is not None and params.get("advance"):
        position = await read(request, lambda session: queue.position(session, video_id))
        if position.index is None and position.next_id is not None:
            return see_other(_query_url(f"/videos/{position.next_id}", queue.params, done=video_id))

    def load(session: Session) -> dict[str, object]:
        video = q.get_video(session, video_id)
        detail = s.video_detail(session, video)
        names = {
            v.id: v.name
            for v in [
                video,
                *(q.get_video(session, comp.component_video_id) for comp in detail.components),
            ]
        }
        source = (
            None if video.source_video_id is None else q.get_video(session, video.source_video_id)
        )
        refs = reads.list_references(
            session, video_id, reads.PageRequest("references", {"video_id": video_id}, 200)
        )
        ref_names = {}
        for ref in refs.items:
            if ref.kind != "assigned_file":
                ref_names[ref.owner_id] = q.get_video(session, ref.owner_id).name
        video_files = [s.file_summary(f) for f in files.files_of_video(session, video_id)]
        return {
            "video": detail,
            "names": names,
            "source": source,
            "files": video_files,
            "compare": _comparison(session, video_files),
            "references": refs.items,
            "ref_names": ref_names,
            "queue": None if queue is None else queue.params,
            "position": None if queue is None else queue.position(session, video_id),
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
        "video.edit.v1",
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
        "video.edit.v1",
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
        "video.delete.v1",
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
        "file.origin.attach.v1",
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
        "file.origin.edit.v1",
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
        "file.origin.correct.v1",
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
        "file.origin.filenames.v1",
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
        "file.origin.remove.v1",
        {"file_id": file_id, "origin_id": origin_id},
        command,
        lambda session: origins.remove(session, file_id, origin_id, command),
    )
    return see_other(f"/files/{file_id}")


# ---------------------------------------------------------------- files

FILE_VIEWS: dict[str, dict[str, Any]] = {
    "all": {"title": "All files"},
    "unidentified": {"title": "Unidentified", "unassigned": True},
    "needs_upgrade": {"title": "Needs upgrade", "assessment": "needs_upgrade"},
    "rejected": {"title": "Rejected", "assessment": "rejected"},
    "provisional": {"title": "Provisional", "provisional": True},
}


MATCH_REASONS = {
    "title_similarity": "similar to the video title",
    "filename_similarity": "similar to a known filename",
    "duration_similarity": "similar duration",
    "partial_hash_match": "same hash as the provisional record",
}


@router.get("/files")
async def files_page(request: Request) -> Response:
    user = await run_in_threadpool(require_user, request)
    params = request.query_params
    view_name = params.get("view") or "all"
    if view_name not in FILE_VIEWS:
        view_name = "all"
    view = FILE_VIEWS[view_name]
    text = params.get("q") or None
    try:
        video_id = int(params.get("video") or 0) or None
    except ValueError:
        video_id = None
    assessment = params.get("assessment") or view.get("assessment")
    if assessment not in (None, *ASSESSMENTS):
        assessment = None
    listing = browse.Listing.parse(
        browse.FILE_SORTS,
        params.get("sort"),
        params.get("dir"),
        params.get("page"),
        params.get("per_page"),
    )

    def load(session: Session) -> dict[str, object]:
        result = browse.browse_files(
            session,
            listing,
            text=text,
            video_id=video_id,
            unassigned=view.get("unassigned"),
            assessment=cast(str | None, assessment),
            provisional=view.get("provisional"),
        )
        names = {f.id: (q.filenames_of(session, f.id) or [""])[0] for f in result.items}
        parents = {f.id: q.parent_ids_of(session, f.id) for f in result.items}
        video_names = {
            f.video_id: q.get_video(session, f.video_id).name
            for f in result.items
            if f.video_id is not None
        }
        video = None if video_id is None else session.get(Video, video_id)
        return {
            "page": result,
            "names": names,
            "parents": parents,
            "video_names": video_names,
            "video": video,
        }

    context = await read(request, load)
    filters: dict[str, object] = {
        "view": None if view_name == "all" else view_name,
        "video": video_id,
        "q": text,
        "assessment": assessment if view_name == "all" else None,
    }
    return render(
        request,
        "files.html",
        user,
        {
            "view": view_name,
            "views": FILE_VIEWS,
            "q": text,
            "assessment": assessment,
            "listing": listing,
            "params": _listing_params(listing, filters),
            "queue": (Queue(listing, text).params if view.get("unassigned") else None),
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
    result = await mutate(
        request,
        "file.create.v1",
        {},
        command,
        lambda session: files.create_file(session, command, services.now()),
    )
    assert isinstance(result, dict)
    return see_other(f"/files/{result['file_id']}")


@router.get("/files/{file_id}")
async def file_page(request: Request, file_id: int) -> Response:
    user = await run_in_threadpool(require_user, request)
    queue = Queue.parse(request.query_params.get)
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
        new_video_name = ""
        if file.video_id is None:
            for suggestion in reads.suggest_for_file(session, file):
                if suggestion.kind == "video":
                    video = q.get_video(session, suggestion.id)
                    ref, label = f"v{video.id}", video.name
                    count = len(files.files_of_video(session, video.id))
                    extra = f"{count} file{'s' if count != 1 else ''}"
                else:
                    other = q.get_file(session, suggestion.id)
                    ref, label = f"#{other.id}", (q.filenames_of(session, other.id) or [""])[0]
                    extra = "provisional record"
                matches.append(
                    {
                        "kind": suggestion.kind,
                        "id": suggestion.id,
                        "ref": ref,
                        "label": label,
                        "extra": extra,
                        "reasons": [MATCH_REASONS.get(x, x) for x in suggestion.reasons],
                    }
                )
            names = q.filenames_of(session, file.id)
            new_video_name = reads.suggested_title(names[0]) if names else ""
        return {
            "queue": None if queue is None else queue.params,
            "position": None if queue is None else queue.position(session, file_id),
            # The note for a file just assigned from the queue, while it is still assigned.
            "done": None
            if done is None or done.video_id is None
            else {"file": done, "video": q.get_video(session, done.video_id)},
            "matches": matches,
            "new_video_name": new_video_name,
            "file": detail,
            "video": None if file.video_id is None else q.get_video(session, file.video_id),
            "parents": parents,
            "children": children,
            "siblings": [s.file_summary(f) for f in siblings],
            "sibling_names": {f.id: (q.filenames_of(session, f.id) or [""])[0] for f in siblings},
            "events": [s.rename_event(e) for e in q.rename_events_of(session, file_id)],
        }

    context = await read(request, load)
    return render(request, "file.html", user, context)


@router.post("/files/{file_id}/assign")
async def file_assign(request: Request, file_id: int) -> Response:
    """Assign an unidentified file to an existing video (a one-field file edit)."""
    _, form = await checked_form(request)
    video_id = form.reference("video_id")
    if video_id is None:
        raise _field_error("video_id", "is required")
    command = build(
        c.FileEdit,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "video_id": video_id,
        },
    )
    await mutate(
        request,
        "file.edit.v1",
        {"file_id": file_id},
        command,
        lambda session: files.edit_file(session, file_id, command),
    )
    return await after_assign(request, form, file_id)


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
        "file.edit.v1",
        {"file_id": file_id},
        command,
        lambda session: files.edit_file(session, file_id, command),
    )
    return see_other(safe_back(form.get("back"), f"/videos/{video_id}"))


class AssignNewVideo(c.RevisionedMutation):
    """Browser-only: create a video and assign the file to it in one transaction."""

    name: NonBlank


@router.post("/files/{file_id}/assign-new")
async def file_assign_new(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    command = build(
        AssignNewVideo,
        {
            "operation_id": _op(form),
            "expected_revision": form.integer("expected_revision"),
            "name": form.get("name") or "",
        },
    )

    def apply(session: Session) -> JsonValue:
        created = videos.create_video(
            session, c.VideoCreate(operation_id=command.operation_id, name=command.name)
        )
        assert isinstance(created, dict)
        video_id = created["video_id"]
        assert isinstance(video_id, int)
        edit = c.FileEdit(
            operation_id=command.operation_id,
            expected_revision=command.expected_revision,
            video_id=video_id,
        )
        files.edit_file(session, file_id, edit)
        return {"video_id": video_id, "file_id": file_id}

    await mutate(request, "web.file.assign_new_video.v1", {"file_id": file_id}, command, apply)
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
        "file.edit.v1",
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
        "file.assessment.set.v1",
        {"file_id": file_id},
        command,
        lambda session: files.set_assessment(session, file_id, command),
    )
    return see_other(safe_back(form.get("back"), f"/files/{file_id}"))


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
        "file.filenames.add.v1",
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
        "file.delete.v1",
        {"file_id": file_id},
        command,
        lambda session: files.delete_file(session, file_id, command),
    )
    return see_other("/files")


# ---------------------------------------------------------------- bulk file changes


class BulkFile(Contract):
    file_id: Id
    expected_revision: Revision


class BulkFiles(c.Mutation):
    """Browser-only: one change applied to several files in one transaction."""

    action: Literal["assign", "assign_new", "assess"]
    files: Annotated[list[BulkFile], Field(min_length=1, max_length=500)]
    video_id: Id | None = None
    name: NonBlank | None = None
    assessment: Assessment | None = None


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
    command = build(BulkFiles, data)

    def apply(session: Session) -> JsonValue:
        video_id = command.video_id
        if command.action == "assign_new":
            assert command.name is not None
            created = videos.create_video(
                session, c.VideoCreate(operation_id=command.operation_id, name=command.name)
            )
            assert isinstance(created, dict)
            assert isinstance(created["video_id"], int)
            video_id = created["video_id"]
        for item in command.files:
            if command.action == "assess":
                assert command.assessment is not None
                files.set_assessment(
                    session,
                    item.file_id,
                    c.AssessmentSet(
                        operation_id=command.operation_id,
                        expected_revision=item.expected_revision,
                        assessment=command.assessment,
                    ),
                )
            else:
                files.edit_file(
                    session,
                    item.file_id,
                    c.FileEdit(
                        operation_id=command.operation_id,
                        expected_revision=item.expected_revision,
                        video_id=video_id,
                    ),
                )
        return {"file_ids": [item.file_id for item in command.files], "video_id": video_id}

    result = await mutate(request, "web.files.bulk.v1", {}, command, apply)
    if command.action == "assign_new" and isinstance(result, dict):
        return see_other(f"/videos/{result['video_id']}")
    return see_other(safe_back(form.get("back"), "/files"))


class KeepOne(c.Mutation):
    """Browser-only: keep one unreviewed file of a video and reject the others in one go."""

    keep: BulkFile
    reject: Annotated[list[BulkFile], Field(min_length=1, max_length=500)]


@router.post("/videos/{video_id}/keep")
async def video_keep_one(request: Request, video_id: int) -> Response:
    _, form = await checked_form(request)
    keep = _bulk_files(form, "keep")
    reject = [f for f in _bulk_files(form, "reject") if f["file_id"] != keep[0]["file_id"]]
    if len(keep) != 1:
        raise _field_error("keep", "choose one file to keep")
    command = build(KeepOne, {"operation_id": _op(form), "keep": keep[0], "reject": reject})

    def apply(session: Session) -> JsonValue:
        decisions: list[tuple[BulkFile, Assessment]] = [
            (command.keep, "kept"),
            *((item, "rejected") for item in command.reject),
        ]
        for item, assessment in decisions:
            file = q.get_file(session, item.file_id)
            if file.video_id != video_id or file.assessment != "unreviewed":
                raise invalid_state(
                    f"File #{file.id} is no longer an unreviewed file of this video.",
                    {"file_id": file.id},
                )
            files.set_assessment(
                session,
                item.file_id,
                c.AssessmentSet(
                    operation_id=command.operation_id,
                    expected_revision=item.expected_revision,
                    assessment=assessment,
                ),
            )
        return {
            "kept_file_id": command.keep.file_id,
            "rejected_file_ids": [item.file_id for item in command.reject],
        }

    await mutate(request, "web.video.keep_one.v1", {"video_id": video_id}, command, apply)
    return see_other(safe_back(form.get("back"), f"/videos/{video_id}"))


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
            session, listing, text=text, kind=kind, assessment=assessment
        ),
    )
    filters: dict[str, object] = {"q": text, "kind": kind, "assessment": assessment}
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
        },
    )


@router.get("/origins/{origin_id}")
async def origin_page(request: Request, origin_id: int) -> Response:
    user = await run_in_threadpool(require_user, request)
    origin, uses = await read(request, lambda session: browse.origin_detail(session, origin_id))
    return render(request, "origin.html", user, {"origin": origin, "uses": uses})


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


@router.post("/actions/preview")
async def action_preview(request: Request) -> Response:
    user, form = await checked_form(request)
    action, parameters = _action_parameters(form)
    try:
        body = _ACTION_ADAPTER.validate_python(
            {"action": action, "parameters": parameters, "resolutions": _resolutions(form)},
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
    back = safe_back(form.get("back"), "/files")
    return render(
        request,
        "preview.html",
        user,
        {
            "preview": preview,
            "back": back,
            "form_fields": [
                (k, v)
                for k, v in form_items(form)
                if k not in ("csrf_token", "operation_id")
                and not k.startswith(("choice:", "value:", "conflict_key"))
            ],
        },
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
    action = peek_payload(command.preview_token).get("action")
    kind = p.ACTION_KINDS.get(action) if isinstance(action, str) else None
    if kind is None or not isinstance(action, str):
        raise ApiError(400, "invalid_preview_token", "The preview token is invalid.")
    services = services_of(request)

    def planner(session: Session, claims: dict[str, JsonValue]) -> Plan:
        return actions.plan_action(session, actions.request_from_claims(claims), services.now)

    result = await mutate(
        request,
        kind,
        {},
        command,
        lambda session: commit(
            services.signer, session, command.preview_token, action, services.now(), planner
        ),
    )
    if action == "merge_video" and isinstance(result, dict):
        # The page the merge started from belonged to the removed video.
        return see_other(f"/videos/{result['survivor_video_id']}")
    return see_other(safe_back(form.get("back"), "/files"))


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
