"""Identifying a file: assigning it to a video, and what is decided along with it."""

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from videx_server.receipts import kinds
from videx_server.services import bulk
from videx_server.web.forms import Form, field_error
from videx_server.web.queues import UnidentifiedFiles, queue_param
from videx_server.web.requests import checked_form, local_path, read, see_other, submit
from videx_server.web.routes.actions import preview_page
from videx_server.web.routes.files import edit_file

router = APIRouter()


async def _assigned_target(request: Request, form: Form, file_id: int) -> str:
    """Back to the file, or in the review queue on to the next unidentified file."""

    def load(session: Session) -> str:
        queue = queue_param(session, form.get, UnidentifiedFiles)
        if queue is None:
            return f"/files/{file_id}"
        position = queue.position(session, file_id)
        return queue.item_url(position.next_id or file_id, done=file_id)

    return await read(request, load)


async def _after_assign(request: Request, form: Form, file_id: int) -> Response:
    return see_other(await _assigned_target(request, form, file_id))


async def _assign(request: Request, form: Form, file_id: int) -> None:
    """Assign the file to the video chosen (a one-field file edit)."""
    video_id = form.reference("video_id")
    if video_id is None:
        raise field_error("video_id", "is required")
    await edit_file(request, form, file_id, {"video_id": video_id})


@router.post("/files/{file_id}/assign")
async def file_assign(request: Request, file_id: int) -> Response:
    """Assign an unidentified file to an existing video."""
    _, form = await checked_form(request)
    await _assign(request, form, file_id)
    return await _after_assign(request, form, file_id)


@router.post("/files/{file_id}/assign-decide")
async def file_assign_decide(request: Request, file_id: int) -> Response:
    """Assign a file and keep or reject it at once, after watching it beside the video's files.

    Keeping it can also reject the video's other unreviewed files (none of them accepted).
    """
    _, form = await checked_form(request)
    fields = {
        "video_id": form.reference("video_id"),
        "assessment": form.get("assessment"),
        "reject": form.revisions("reject") if form.all("reject") else [],
    }
    await submit(
        request,
        form,
        kinds.WEB_ASSIGN_DECIDE,
        {"file_id": file_id},
        bulk.AssignAndDecide,
        fields,
        lambda session, command: bulk.assign_and_decide(session, file_id, command),
    )
    return await _after_assign(request, form, file_id)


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
        raise field_error("old_file_id", "is required")
    await _assign(request, form, file_id)
    queue = await read(request, lambda session: queue_param(session, form.get, UnidentifiedFiles))
    back = await _assigned_target(request, form, file_id)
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
        cancel=queue.item_url(file_id) if queue else f"/files/{file_id}",
        form_fields=fields,
    )


@router.post("/files/{file_id}/assign-new")
async def file_assign_new(request: Request, file_id: int) -> Response:
    _, form = await checked_form(request)
    await submit(
        request,
        form,
        kinds.WEB_ASSIGN_NEW_VIDEO,
        {"file_id": file_id},
        bulk.AssignNewVideo,
        {"name": form.get("name") or ""},
        lambda session, command: bulk.assign_new_video(session, file_id, command),
    )
    return await _after_assign(request, form, file_id)


@router.post("/videos/{video_id}/files/{file_id}/unassign")
async def file_unassign(request: Request, video_id: int, file_id: int) -> Response:
    """Detach a file from its video (a one-field file edit clearing ``video_id``)."""
    _, form = await checked_form(request)
    await edit_file(request, form, file_id, {"video_id": None})
    return see_other(local_path(form.get("back"), f"/videos/{video_id}"))
