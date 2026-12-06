"""The browser side: sign-in, page rendering, and the pages shared by videos and files.

Pages are plain HTML forms with no JavaScript. Signing in with the API key sets a cookie
holding an expiry and its HMAC under the key, so changing the key signs every browser out and
the server keeps no session state. Forms are protected from other sites by the SameSite cookie
and by refusing any POST that the browser says came from elsewhere.
"""

import hashlib
import hmac
import time
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import AfterValidator, BaseModel
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from videx.server import actions, views
from videx.server.catalog import RefusedError, get_file, get_video
from videx.server.context import App, Tx, Videx
from videx.server.db import CLIPS, DERIVATIONS, File, Video
from videx.wire import ASSESSMENTS

COOKIE = "videx"
LIFETIME_S = 7 * 24 * 3600
PER_PAGE = 100


def _size(value: int | None) -> str:
    if value is None:
        return "—"
    power = min(4, max(0, (value.bit_length() - 1) // 10))
    return f"{value} B" if power == 0 else f"{value / 1024**power:.1f} {'KMGT'[power - 1]}iB"


def _duration(micros: int | None) -> str:
    if micros is None:
        return "—"
    minutes, seconds = divmod(micros // 1_000_000, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def _bitrate(bps: int | None) -> str:
    return "—" if not bps else f"{bps / 1_000_000:.1f} Mbit/s"


def _when(micros: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(micros / 1_000_000))


def url(path: str, **query: str | int | None) -> str:
    """``path`` with the given query, leaving out empty values."""
    kept = {k: v for k, v in query.items() if v not in (None, "", 0)}
    return f"{path}?{urlencode(kept)}" if kept else path


templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
_HELPERS: dict[str, object] = {
    "size": _size,
    "duration": _duration,
    "bitrate": _bitrate,
    "when": _when,
    "url": url,
    "ASSESSMENTS": ASSESSMENTS,
    "CLIPS": CLIPS,
    "DERIVATIONS": DERIVATIONS,
}


def render(request: Request, name: str, status: int = 200, **context: object) -> HTMLResponse:
    """The template ``name``, which also sees the formatting helpers above."""
    return templates.TemplateResponse(request, name, _HELPERS | context, status_code=status)


def see_other(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def page_of[T](items: list[T], page: int) -> list[T]:
    return items[(page - 1) * PER_PAGE : page * PER_PAGE]


def local(path: str) -> str:
    """Only a path on this site may be redirected to; anything else goes home."""
    return path if path.startswith("/") and not path.startswith(("//", "/\\")) else "/"


Back = Annotated[str, AfterValidator(local)]


def video_number(text: str) -> int | None:
    """``v12``, ``#12`` or ``12``; empty means none."""
    digits = text.strip().lstrip("v#V")
    if not digits:
        return None
    if not digits.isdigit():
        raise RefusedError(f"{text!r} is not a video number such as v12.")
    return int(digits)


class Walk(BaseModel):
    """Where a page stands in a one-by-one queue; ``at`` is its place when it was shown."""

    queue: bool = False
    at: int = 0
    done: int = 0


def moved_on(path: str, ids: list[int], current: int, walk: Walk) -> RedirectResponse | None:
    """A queue page whose item has just left the queue gives way to the one now in its place."""
    if not walk.queue or current in ids or not ids:
        return None
    at = min(walk.at, len(ids) - 1)
    return see_other(url(f"{path}/{ids[at]}", queue=1, at=at, done=current))


# ---------------------------------------------------------------- signing in


def _signature(api_key: str, expiry: int) -> str:
    return hmac.new(api_key.encode(), str(expiry).encode(), hashlib.sha256).hexdigest()


def _signed_in(app: Videx, request: Request) -> bool:
    expiry, _, signature = request.cookies.get(COOKIE, "").partition(".")
    if not expiry.isdigit() or int(expiry) < time.time():
        return False
    return hmac.compare_digest(signature, _signature(app.api_key, int(expiry)))


def _same_site(request: Request) -> None:
    """Refuse a form posted from another site (when the browser says where it came from)."""
    site = request.headers.get("sec-fetch-site")
    origin = request.headers.get("origin")
    if site is not None:
        trusted = site in ("same-origin", "none")
    else:
        trusted = origin is None or urlsplit(origin).netloc == request.headers.get("host")
    if request.method == "POST" and not trusted:
        raise HTTPException(403, "Forms must be sent from Videx's own pages.")


def signed_in(request: Request, app: App) -> None:
    """Pages need a signed-in browser; any other is sent to sign in first."""
    _same_site(request)
    if not _signed_in(app, request):
        here = f"{request.url.path}?{request.url.query}" if request.url.query else request.url.path
        raise HTTPException(303, headers={"Location": url("/sign-in", next=here)})


public = APIRouter(include_in_schema=False, dependencies=[Depends(_same_site)])
router = APIRouter(include_in_schema=False, dependencies=[Depends(signed_in)])


@public.get("/sign-in")
def sign_in_page(request: Request) -> HTMLResponse:
    return render(request, "sign_in.html")


@public.post("/sign-in", response_model=None)
def sign_in(
    request: Request, app: App, api_key: Annotated[str, Form()]
) -> HTMLResponse | RedirectResponse:
    if not hmac.compare_digest(api_key.encode(), app.api_key.encode()):
        return render(request, "sign_in.html", 401, error="That is not the API key.")
    expiry = int(time.time()) + LIFETIME_S
    response = see_other(local(request.query_params.get("next", "/")))
    secure = request.url.scheme == "https"
    value = f"{expiry}.{_signature(app.api_key, expiry)}"
    response.set_cookie(
        COOKIE, value, max_age=LIFETIME_S, httponly=True, samesite="lax", secure=secure
    )
    return response


@public.post("/sign-out")
def sign_out() -> RedirectResponse:
    response = see_other("/sign-in")
    response.delete_cookie(COOKIE)
    return response


# ---------------------------------------------------------------- overview


def _count(session: Session, table: type[File | Video], *where: ColumnElement[bool]) -> int:
    return session.scalar(select(func.count()).select_from(table).where(*where)) or 0


@router.get("/")
def home(request: Request, session: Tx) -> HTMLResponse:
    counts = {
        "videos": _count(session, Video),
        "files": _count(session, File),
        "unidentified": _count(session, File, File.video_id.is_(None)),
        "unreviewed": _count(session, File, File.assessment == "unreviewed"),
        "needs_upgrade": _count(session, File, File.assessment == "needs_upgrade"),
        "to_compare": len(views.video_rows(session, "", "", "to_compare")),
        "no_source": len(views.video_rows(session, "", "missing_source", "")),
    }
    recent = list(session.scalars(views.file_query("unidentified", "", None, "-id").limit(10)))
    names = views.first_names(session, (f.id for f in recent))
    return render(request, "home.html", counts=counts, recent=recent, names=names)


# ---------------------------------------------------------------- previewed actions

type Action = Literal["replace", "keep-encode", "merge"]


class ActionForm(BaseModel):
    subject: int
    other: int = 0
    back: Back
    digest: str = ""


def plan_for(session: Session, action: Action, form: ActionForm) -> actions.Plan:
    match action:
        case "replace":
            old, new = get_file(session, form.subject), get_file(session, form.other)
            return actions.plan_replace(session, old, new)
        case "keep-encode":
            return actions.plan_keep_encode(session, get_file(session, form.subject))
        case "merge":
            duplicate, survivor = get_video(session, form.subject), get_video(session, form.other)
            return actions.plan_merge_videos(session, duplicate, survivor)


def preview(request: Request, session: Session, action: Action, form: ActionForm) -> HTMLResponse:
    """The plan, to confirm or go back from; nothing is changed yet."""
    return render(
        request, "preview.html", action=action, form=form, plan=plan_for(session, action, form)
    )


@router.post("/actions/{action}", response_model=None)
def act(
    request: Request, session: Tx, action: Action, form: Annotated[ActionForm, Form()]
) -> HTMLResponse | RedirectResponse:
    """Apply the plan only when it is still exactly the plan that was shown; else show it."""
    plan = plan_for(session, action, form)
    if not isinstance(plan, actions.Ready) or form.digest != plan.digest:
        stale = bool(form.digest)
        return render(request, "preview.html", action=action, form=form, plan=plan, stale=stale)
    plan.apply()
    return see_other(form.back)
