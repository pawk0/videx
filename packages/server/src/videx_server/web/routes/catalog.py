"""The home page, and the suggestions of record picker fields."""

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from videx_server.errors import ApiError
from videx_server.services import browse, pick
from videx_server.services import queries as q
from videx_server.web.requests import read, require_user
from videx_server.web.templating import render

router = APIRouter()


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
