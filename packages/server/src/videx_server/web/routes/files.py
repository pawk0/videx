"""The file list, a file, and the forms that change files."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from videx_contracts.api import commands as c
from videx_server.db.models import File, FileAddition, Video
from videx_server.errors import not_found
from videx_server.naming import titles
from videx_server.receipts import kinds
from videx_server.services import browse, bulk, files, ignored_phrases
from videx_server.services import queries as q
from videx_server.services import serialize as s
from videx_server.web.forms import Form, field_error
from videx_server.web.listings import (
    ASSESSMENT_FILTERS,
    file_filter_params,
    file_filters,
    file_list_title,
    int_param,
    listing_params,
)
from videx_server.web.matches import suggested_matches
from videx_server.web.queues import UnidentifiedFiles, queue_param
from videx_server.web.requests import (
    checked_form,
    local_path,
    read,
    require_user,
    see_other,
    services_of,
    submit,
)
from videx_server.web.templating import issue_sentence, render

router = APIRouter()


def _fingerprint(form: Form) -> dict[str, Any]:
    """A fingerprint whose hash or size may be unknown."""
    full_hash = form.text("full_hash")
    return {
        "hash_algorithm": "blake3" if full_hash else None,
        "full_hash": full_hash,
        "byte_size": form.integer("byte_size"),
    }


@router.get("/files")
async def files_page(request: Request) -> Response:
    user = await run_in_threadpool(require_user, request)
    params = request.query_params
    filters = file_filters(params.get)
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
            "added": q.additions_of_files(session, ids),
            "parents": q.parent_ids_by_file(session, ids),
            "video_names": q.video_names(session, (f.video_id for f in result.items)),
            "video": video,
            "rejected_unidentified": browse.rejected_unidentified_count(session, filters)
            if filters.hides_rejected
            else 0,
        }

    context = await read(request, load)
    filter_params = file_filter_params(filters)
    return render(
        request,
        "files.html",
        user,
        {
            "title": file_list_title(filters),
            "filters": filters,
            "filter_params": filter_params,
            "fingerprint": filter_params["fingerprint"],
            "assessment_filters": ASSESSMENT_FILTERS,
            "checks_filters": browse.CHECKS_FILTERS,
            "listing": listing,
            "params": listing_params(listing, filter_params),
            "start_queue": UnidentifiedFiles(listing, filters).start_fields
            if filters.queues
            else None,
            **context,
        },
    )


@router.post("/files")
async def file_create(request: Request) -> Response:
    _, form = await checked_form(request)
    fields: dict[str, Any] = {
        "video_id": form.reference("video_id"),
        "fingerprint": _fingerprint(form),
        "assessment": form.get("assessment") or "unreviewed",
        "notes": form.text("notes"),
        "flaws": form.text("flaws"),
        "filenames": form.lines("filenames"),
    }
    if form.text("origin_value"):
        fields["origins"] = [
            {"kind": form.get("origin_kind") or "website", "value": form.get("origin_value")}
        ]
    services = services_of(request)
    outcome = await submit(
        request,
        form,
        kinds.FILE_CREATE,
        {},
        c.FileCreate,
        fields,
        lambda session, command: files.create_file(session, command, services.now()),
    )
    return see_other(f"/files/{outcome.result(c.FileResult).file_id}")


@router.get("/files/{file_id}")
async def file_page(request: Request, file_id: int) -> Response:
    user = await run_in_threadpool(require_user, request)
    done_id = int_param(request.query_params.get("done"))

    def load(session: Session) -> dict[str, object]:
        file = q.get_file(session, file_id)
        queue = queue_param(session, request.query_params.get, UnidentifiedFiles)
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
            matches = suggested_matches(session, services_of(request).match_indexes, file)
            names = q.filenames_of(session, file.id)
            if names:
                new_video_name = titles.suggested_title(names[0], ignored_phrases.pattern(session))
                plain_video_name = titles.plain_title(names[0])
        return {
            "queue": queue,
            "position": None if queue is None else queue.position(session, file_id),
            # The note for a file just assigned from the queue, while it is still assigned.
            "done": None
            if done is None or done.video_id is None
            else {"file": done, "video": q.get_video(session, done.video_id)},
            "matches": matches,
            "new_video_name": new_video_name,
            "plain_video_name": plain_video_name,
            "file": detail,
            "added": session.get(FileAddition, file_id),
            "checked_by_older": browse.checked_by_older(detail),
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


async def edit_file(request: Request, form: Form, file_id: int, fields: dict[str, Any]) -> None:
    """Change only the ``fields`` given."""
    await submit(
        request,
        form,
        kinds.FILE_EDIT,
        {"file_id": file_id},
        c.FileEdit,
        fields,
        lambda session, command: files.edit_file(session, file_id, command),
    )


@router.post("/files/{file_id}/edit")
async def file_edit(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    fields: dict[str, Any] = {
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
                "width": form.integer("width"),
                "height": form.integer("height"),
                "scan_type": form.text("scan_type"),
            },
        },
    }
    if form.get("provisional") == "1":
        fields["fingerprint"] = _fingerprint(form)
    await edit_file(request, form, file_id, fields)
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/assessment")
async def file_assessment(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    await submit(
        request,
        form,
        kinds.FILE_ASSESSMENT_SET,
        {"file_id": file_id},
        c.AssessmentSet,
        {"assessment": form.get("assessment")},
        lambda session, command: files.set_assessment(session, file_id, command),
    )
    return see_other(local_path(form.get("back"), f"/files/{file_id}"))


@router.post("/files/{file_id}/detections")
async def file_detection(request: Request, file_id: int) -> Response:
    """Dismiss, or restore, one detected issue."""
    _, form = await checked_form(request)
    await submit(
        request,
        form,
        kinds.FILE_DETECTION_DISMISS,
        {"file_id": file_id},
        c.DetectionDismissal,
        {"code": form.get("code"), "dismissed": form.get("dismissed") == "1"},
        lambda session, command: files.set_detection_dismissed(session, file_id, command),
    )
    return see_other(f"/files/{file_id}#issues")


def _with_flaw(flaws: str | None, sentence: str) -> str:
    """The flaws text with a detected issue's sentence added on its own line."""
    return f"{flaws.rstrip()}\n{sentence}" if flaws and flaws.strip() else sentence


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
        return _with_flaw(file.flaws, issue_sentence(detection))

    flaws = await read(request, load)
    await edit_file(request, form, file_id, {"flaws": flaws})
    return see_other(f"/files/{file_id}#issues")


@router.post("/files/{file_id}/filenames")
async def file_filenames(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    await submit(
        request,
        form,
        kinds.FILE_FILENAMES_ADD,
        {"file_id": file_id},
        c.FilenamesAdd,
        {"filenames": form.lines("filenames")},
        lambda session, command: files.add_filenames(session, file_id, command),
    )
    return see_other(f"/files/{file_id}")


@router.post("/files/{file_id}/delete")
async def file_delete(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    await submit(
        request,
        form,
        kinds.FILE_DELETE,
        {"file_id": file_id},
        c.DeleteCommand,
        {},
        lambda session, command: files.delete_file(session, file_id, command),
    )
    return see_other("/files")


@router.post("/files/bulk")
async def files_bulk(request: Request) -> Response:
    _, form = await checked_form(request)
    action = form.get("bulk_action") or ""
    fields: dict[str, Any] = {"action": action, "files": form.revisions("file")}
    match action:
        case "assign":
            video_id = form.reference("video_id")
            if video_id is None:
                raise field_error("video_id", "choose the video to assign")
            fields["video_id"] = video_id
        case "assign_new":
            fields["name"] = form.get("name") or ""
        case "assess":
            fields["assessment"] = form.get("assessment")
        case _:
            raise field_error("bulk_action", "unknown action")
    outcome = await submit(
        request, form, kinds.WEB_FILES_BULK, {}, bulk.BulkFiles, fields, bulk.change_files
    )
    created = outcome.result(bulk.BulkFilesResult).video_id
    if action == "assign_new" and created is not None:
        return see_other(f"/videos/{created}")
    return see_other(local_path(form.get("back"), "/files"))
