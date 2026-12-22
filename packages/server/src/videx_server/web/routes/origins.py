"""The origins of files: the list, one origin, and the forms that change them."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from videx_contracts.api import commands as c
from videx_contracts.common import ASSESSMENTS, ORIGIN_KINDS
from videx_server.receipts import kinds
from videx_server.services import browse, origins
from videx_server.web.forms import Form
from videx_server.web.listings import listing_params
from videx_server.web.requests import (
    checked_form,
    read,
    require_user,
    see_other,
    services_of,
    submit,
)
from videx_server.web.templating import render

router = APIRouter()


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
            "params": listing_params(listing, filters),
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
    services = services_of(request)
    await submit(
        request,
        form,
        kinds.WEB_ORIGIN_WARNING,
        {"origin_id": origin_id},
        origins.OriginWarningEdit,
        {"warning": form.text("warning"), "expected": form.text("expected")},
        lambda session, command: origins.set_warning(session, origin_id, command, services.now()),
    )
    return see_other(f"/origins/{origin_id}")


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
    services = services_of(request)
    await submit(
        request,
        form,
        kinds.FILE_ORIGIN_ATTACH,
        {"file_id": file_id},
        c.FileOriginAttach,
        {"origin": _origin_input(form), "filenames": form.all("filenames")},
        lambda session, command: origins.attach(session, file_id, command, services.now()),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/origins/{origin_id}/edit")
async def origin_edit(request: Request, file_id: int, origin_id: int) -> Response:
    _, form = await checked_form(request)
    await submit(
        request,
        form,
        kinds.FILE_ORIGIN_EDIT,
        {"file_id": file_id, "origin_id": origin_id},
        c.OriginEdit,
        {"label": form.text("label"), "notes": form.text("notes")},
        lambda session, command: origins.edit(session, file_id, origin_id, command),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/origins/{origin_id}/correct")
async def origin_correct(request: Request, file_id: int, origin_id: int) -> Response:
    _, form = await checked_form(request)
    fields = {
        "destination": {"kind": form.get("kind") or "", "value": form.get("value") or ""},
        "label": form.text("label"),
        "notes": form.text("notes"),
    }
    await submit(
        request,
        form,
        kinds.FILE_ORIGIN_CORRECT,
        {"file_id": file_id, "origin_id": origin_id},
        c.OriginCorrect,
        fields,
        lambda session, command: origins.correct(session, file_id, origin_id, command),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/origins/{origin_id}/filenames")
async def origin_filenames(request: Request, file_id: int, origin_id: int) -> Response:
    """Checkbox form: `linked` lists the links shown when rendered, `filenames` the checked ones."""
    _, form = await checked_form(request)
    linked, checked = form.all("linked"), form.all("filenames")
    fields = {
        "add": [n for n in dict.fromkeys(checked) if n not in linked],
        "remove": [n for n in dict.fromkeys(linked) if n not in checked],
    }
    await submit(
        request,
        form,
        kinds.FILE_ORIGIN_FILENAMES,
        {"file_id": file_id, "origin_id": origin_id},
        c.OriginFilenames,
        fields,
        lambda session, command: origins.change_filenames(session, file_id, origin_id, command),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/origins/{origin_id}/remove")
async def origin_remove(request: Request, file_id: int, origin_id: int) -> Response:
    _, form = await checked_form(request)
    await submit(
        request,
        form,
        kinds.FILE_ORIGIN_REMOVE,
        {"file_id": file_id, "origin_id": origin_id},
        c.OriginRemove,
        {},
        lambda session, command: origins.remove(session, file_id, origin_id, command),
    )
    return see_other(f"/files/{file_id}")
