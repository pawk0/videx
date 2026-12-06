"""Video pages: the list, one video with its files to compare, and edits to a video."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select

from videx.server import catalog, views
from videx.server.context import Tx
from videx.server.db import Clip, File, Video
from videx.server.web import Walk, moved_on, page_of, render, see_other, signed_in, video_number

router = APIRouter(include_in_schema=False, dependencies=[Depends(signed_in)])


class VideoFilters(BaseModel):
    q: str = ""
    clip: str = ""
    files: str = ""
    sort: str = ""
    page: int = 1


@router.get("/videos")
def videos(request: Request, session: Tx, f: Annotated[VideoFilters, Query()]) -> HTMLResponse:
    rows = views.sort_videos(views.video_rows(session, f.q, f.clip, f.files), f.sort)
    shown = page_of(rows, f.page)
    return render(
        request, "videos.html", rows=shown, total=len(rows), f=f, FILTERS=views.VIDEO_FILTERS
    )


class VideoForm(BaseModel):
    name: str
    clip: Clip = "unknown"
    source: str = ""
    notes: str = ""


def _save(session: Tx, video: Video, form: VideoForm) -> None:
    if not form.name.strip():
        raise catalog.RefusedError("A video needs a name.")
    video.name, video.notes = form.name.strip(), form.notes.strip() or None
    session.flush()
    catalog.set_source(session, video, form.clip, video_number(form.source))


@router.post("/videos")
def create(session: Tx, form: Annotated[VideoForm, Form()]) -> RedirectResponse:
    video = Video(name="")
    session.add(video)
    _save(session, video, form)
    return see_other(f"/videos/{video.id}")


@router.get("/videos/{video_id}", response_model=None)
def video(
    request: Request, session: Tx, video_id: int, walk: Annotated[Walk, Query()]
) -> HTMLResponse | RedirectResponse:
    shown = catalog.get_video(session, video_id)
    ids = views.compare_queue(session) if walk.queue else []
    if redirect := moved_on("/videos", ids, video_id, walk):
        return redirect
    files = list(session.scalars(select(File).where(File.video_id == video_id).order_by(File.id)))
    return render(
        request,
        "video.html",
        video=shown,
        files=files,
        links=views.links(session, shown),
        compare=views.comparison(session, files),
        queue=views.Queue(ids, video_id) if walk.queue else None,
        done=walk.done,
    )


@router.post("/videos/{video_id}/edit")
def edit(session: Tx, video_id: int, form: Annotated[VideoForm, Form()]) -> RedirectResponse:
    _save(session, catalog.get_video(session, video_id), form)
    return see_other(f"/videos/{video_id}")


@router.post("/videos/{video_id}/components")
def components(session: Tx, video_id: int, lines: Annotated[str, Form()] = "") -> RedirectResponse:
    """One component per line: its video number, then optional notes."""
    entries: list[tuple[int, str | None]] = []
    for line in filter(None, (raw.strip() for raw in lines.splitlines())):
        number, _, notes = line.partition(" ")
        entries.append((video_number(number) or 0, notes.strip() or None))
    catalog.set_components(session, catalog.get_video(session, video_id), entries)
    return see_other(f"/videos/{video_id}")


@router.post("/videos/{video_id}/delete")
def delete(session: Tx, video_id: int) -> RedirectResponse:
    catalog.delete_video(session, catalog.get_video(session, video_id))
    return see_other("/videos")
