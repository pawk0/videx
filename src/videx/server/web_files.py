"""File pages: the list with bulk changes, one file, identifying it, and edits to a file."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from videx.server import actions, catalog, views
from videx.server.context import Tx
from videx.server.db import Derivation, File, Video
from videx.server.web import (
    PER_PAGE,
    ActionForm,
    Back,
    Walk,
    moved_on,
    preview,
    render,
    see_other,
    signed_in,
    video_number,
)
from videx.wire import Assessment, Positive, ScanType

router = APIRouter(include_in_schema=False, dependencies=[Depends(signed_in)])


class FileFilters(BaseModel):
    view: str = "all"
    q: str = ""
    video: int | None = None
    sort: str = ""
    page: int = 1


@router.get("/files")
def files(request: Request, session: Tx, f: Annotated[FileFilters, Query()]) -> HTMLResponse:
    query = views.file_query(f.view, f.q, f.video, f.sort)
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    shown = list(session.scalars(query.limit(PER_PAGE).offset((f.page - 1) * PER_PAGE)))
    ids = [file.id for file in shown]
    sources = {i: catalog.parent_ids(session, i) for i in ids} if f.view == "needs_upgrade" else {}
    assigned = select(Video).where(Video.id.in_([f.video_id for f in shown if f.video_id]))
    videos = {v.id: v for v in session.scalars(assigned)}
    return render(
        request,
        "files.html",
        files=shown,
        total=total,
        f=f,
        names=views.first_names(session, ids),
        videos=videos,
        sources=sources,
        VIEWS=views.FILE_VIEWS,
    )


def _existing(session: Session, text: str) -> int | None:
    number = video_number(text)
    return None if number is None else catalog.get_video(session, number).id


def _new_video(session: Session, name: str) -> int:
    if not name.strip():
        raise catalog.RefusedError("A video needs a name.")
    video = Video(name=name.strip())
    session.add(video)
    session.flush()
    return video.id


class Bulk(BaseModel):
    file: list[int] = []
    op: Literal["assign", "assign_new", "assess"]
    video: str = ""
    name: str = ""
    assessment: Assessment = "unreviewed"
    back: Back


@router.post("/files/bulk")
def bulk(session: Tx, form: Annotated[Bulk, Form()]) -> RedirectResponse:
    chosen = [catalog.get_file(session, i) for i in form.file]
    match form.op:
        case "assess":
            for file in chosen:
                file.assessment = form.assessment
        case "assign" | "assign_new" as op:
            target = (
                _existing(session, form.video) if op == "assign" else _new_video(session, form.name)
            )
            for file in chosen:
                file.video_id = target
    return see_other(form.back)


@router.get("/files/{file_id}", response_model=None)
def file(
    request: Request,
    session: Tx,
    file_id: int,
    walk: Annotated[Walk, Query()],
    find: str = "",
) -> HTMLResponse | RedirectResponse:
    shown = catalog.get_file(session, file_id)
    ids = views.unidentified_ids(session) if walk.queue else []
    if redirect := moved_on("/files", ids, file_id, walk):
        return redirect
    parents = [catalog.get_file(session, i) for i in catalog.parent_ids(session, file_id)]
    children = [catalog.get_file(session, i) for i in catalog.child_ids(session, file_id)]
    same_video = (File.video_id == shown.video_id, File.id != file_id, File.video_id.is_not(None))
    siblings = list(session.scalars(select(File).where(*same_video)))
    related = [file_id, *(f.id for f in parents + children + siblings)]
    return render(
        request,
        "file.html",
        file=shown,
        video=session.get(Video, shown.video_id) if shown.video_id else None,
        names=catalog.names_of(session, file_id),
        origins={f.id: catalog.origins_of(session, f.id) for f in [shown, *parents]},
        parents=parents,
        children=children,
        siblings=siblings,
        first=views.first_names(session, related),
        history=catalog.history(session, file_id),
        suggestions=views.suggestions(session, shown) if shown.video_id is None else [],
        found=catalog.search_videos(session, find) if find else [],
        find=find,
        queue=views.Queue(ids, file_id) if walk.queue else None,
        done=session.get(File, walk.done) if walk.done else None,
    )


class Assign(BaseModel):
    video: str = ""
    name: str = ""  # A new video's name, when no number is given.
    replace: int = 0  # An accepted file of that video to replace with this one, after a preview.
    back: Back


@router.post("/files/{file_id}/assign", response_model=None)
def assign(
    request: Request, session: Tx, file_id: int, form: Annotated[Assign, Form()]
) -> HTMLResponse | RedirectResponse:
    shown = catalog.get_file(session, file_id)
    shown.video_id = _existing(session, form.video) or _new_video(session, form.name)
    if form.replace:
        then = ActionForm(subject=form.replace, other=file_id, back=form.back)
        return preview(request, session, "replace", then)
    return see_other(form.back)


@router.post("/files/{file_id}/unassign")
def unassign(session: Tx, file_id: int, back: Annotated[Back, Form()]) -> RedirectResponse:
    catalog.get_file(session, file_id).video_id = None
    return see_other(back)


class Decide(BaseModel):
    video: int
    assessment: Assessment
    reject: list[int] = []
    back: Back


@router.post("/files/{file_id}/decide")
def decide(session: Tx, file_id: int, form: Annotated[Decide, Form()]) -> RedirectResponse:
    """Assign (if need be) and assess this file, rejecting the other files listed."""
    video, keep = catalog.get_video(session, form.video), catalog.get_file(session, file_id)
    match actions.plan_keep_one(session, video, keep, form.reject, form.assessment):
        case actions.Blocked(reasons=reasons):
            raise catalog.RefusedError(" ".join(reasons))
        case actions.Ready() as plan:
            plan.apply()
    return see_other(form.back)


@router.post("/files/{file_id}/assessment")
def assess(
    session: Tx,
    file_id: int,
    assessment: Annotated[Assessment, Form()],
    back: Annotated[Back, Form()],
) -> RedirectResponse:
    catalog.get_file(session, file_id).assessment = assessment
    return see_other(back)


class FileEdit(BaseModel):
    video: str = ""
    derivation: Derivation | None = None
    parents: str = ""
    duration_us: int | None = None
    container: str = ""
    video_codec: str = ""
    width: Positive | None = None
    height: Positive | None = None
    scan_type: ScanType | None = None
    bitrate_bps: Positive | None = None
    notes: str = ""
    flaws: str = ""


def _numbers(text: str) -> set[int]:
    words = text.replace(",", " ").replace("#", " ").split()
    if not all(w.isdigit() for w in words):
        raise catalog.RefusedError("List file numbers such as #12, #15.")
    return {int(w) for w in words}


@router.post("/files/{file_id}/edit")
def edit(session: Tx, file_id: int, form: Annotated[FileEdit, Form()]) -> RedirectResponse:
    shown = catalog.get_file(session, file_id)
    if (form.width is None) != (form.height is None):
        raise catalog.RefusedError("Give both width and height, or neither.")
    shown.video_id = _existing(session, form.video)
    catalog.set_parents(session, shown, form.derivation, _numbers(form.parents))
    shown.duration_us, shown.bitrate_bps = form.duration_us, form.bitrate_bps
    shown.container, shown.video_codec = (
        form.container.strip() or None,
        form.video_codec.strip() or None,
    )
    shown.width, shown.height, shown.scan_type = form.width, form.height, form.scan_type
    shown.notes, shown.flaws = form.notes.strip() or None, form.flaws.strip() or None
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/names")
def add_names(session: Tx, file_id: int, names: Annotated[str, Form()]) -> RedirectResponse:
    for name in filter(None, (n.strip() for n in names.splitlines())):
        catalog.add_name(session, catalog.get_file(session, file_id).id, name)
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/origins")
def origins(
    session: Tx, file_id: int, add: Annotated[str, Form()] = "", remove: Annotated[str, Form()] = ""
) -> RedirectResponse:
    catalog.add_origin(session, catalog.get_file(session, file_id).id, add)
    if remove:
        catalog.remove_origin(session, file_id, remove)
    return see_other(f"/files/{file_id}#origins")


@router.post("/files/{file_id}/delete")
def delete(session: Tx, file_id: int) -> RedirectResponse:
    catalog.delete_file(session, catalog.get_file(session, file_id))
    return see_other("/files")
