"""The video list, a video and its Compare panel, and the forms that change videos."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from videx_contracts.api import commands as c
from videx_server.db.models import Video
from videx_server.receipts import kinds
from videx_server.services import browse, bulk, files, pick, videos
from videx_server.services import queries as q
from videx_server.services import serialize as s
from videx_server.web.comparison import comparison
from videx_server.web.forms import Form, field_error
from videx_server.web.listings import (
    int_param,
    listing_params,
    sort_params,
    video_filter_params,
    video_filters,
    video_list_title,
)
from videx_server.web.queues import VideosToCompare, queue_param
from videx_server.web.requests import (
    checked_form,
    local_path,
    read,
    require_user,
    see_other,
    submit,
)
from videx_server.web.templating import render

router = APIRouter()


@router.get("/videos")
async def videos_page(request: Request) -> Response:
    user = await run_in_threadpool(require_user, request)
    params = request.query_params
    filters = video_filters(params.get)
    file_filter = params.get("files") or None
    if file_filter not in browse.VIDEO_FILE_FILTERS:
        file_filter = None
    comparing = file_filter == "to_compare"
    listing = browse.Listing.parse(
        browse.COMPARE_SORTS if comparing else browse.VIDEO_SORTS,
        params.get("sort"),
        params.get("dir"),
        params.get("page"),
        params.get("per_page"),
    )

    def load(
        session: Session,
    ) -> tuple[
        browse.BrowsePage[Any],
        dict[int, dict[str, int]],
        dict[int, browse.FileGap],
        dict[int, browse.UnreviewedSize],
        dict[int, int],
        dict[int, browse.NewestFile],
    ]:
        page = browse.browse_videos(session, listing, filters, file_filter)
        ids = [v.id for v in page.items]
        gaps = browse.file_gaps(session, ids) if comparing else {}
        sizes = browse.unreviewed_sizes(session, ids) if comparing else {}
        same = browse.same_stream_counts(session, ids) if comparing else {}
        newest = browse.newest_files(session, ids) if comparing else {}
        return page, browse.assessment_counts(session, ids), gaps, sizes, same, newest

    result, counts, gaps, sizes, same_streams, newest_files = await read(request, load)
    filter_params = {**video_filter_params(filters), "files": file_filter}
    return render(
        request,
        "videos.html",
        user,
        {
            "page": result,
            "counts": counts,
            "listing": listing,
            "params": listing_params(listing, filter_params),
            "q": filters.text,
            "clip": filters.clip,
            "wanted": filter_params["wanted"],
            "clip_filters": browse.CLIP_FILTERS,
            "title": video_list_title(filters.clip, file_filter),
            "file_filter": file_filter,
            "file_filters": browse.VIDEO_FILE_FILTERS,
            "gaps": gaps,
            "unreviewed_sizes": sizes,
            "same_streams": same_streams,
            "newest_files": newest_files,
            "start_queue": VideosToCompare(listing, filters).start_fields if comparing else None,
        },
    )


@router.post("/videos")
async def video_create(request: Request) -> Response:
    _, form = await checked_form(request)
    fields = {
        "name": form.get("name") or "",
        "notes": form.text("notes"),
        "clip_classification": form.get("clip_classification") or "unknown",
        "source_video_id": form.reference("source_video_id"),
    }
    outcome = await submit(
        request, form, kinds.VIDEO_CREATE, {}, c.VideoCreate, fields, videos.create_video
    )
    return see_other(f"/videos/{outcome.result(c.VideoResult).video_id}")


@router.get("/videos/{video_id}")
async def video_page(request: Request, video_id: int) -> Response:
    user = await run_in_threadpool(require_user, request)
    params = request.query_params
    done_id = int_param(params.get("done"))
    listing = browse.Listing.parse(
        browse.FILE_SORTS, params.get("files_sort"), params.get("files_dir"), None, None
    )
    show_all = params.get("files_show") == "all"

    def load(session: Session) -> dict[str, object]:
        video = q.get_video(session, video_id)
        queue = queue_param(session, params.get, VideosToCompare)
        detail = s.video_detail(session, video)
        names = {
            video.id: video.name,
            **q.video_names(session, (comp.component_video_id for comp in detail.components)),
        }
        source = (
            None if video.source_video_id is None else q.get_video(session, video.source_video_id)
        )
        # Its files are references too, but the page lists them already.
        refs = [
            ref for ref in q.references_to_video(session, video_id) if ref.kind != "assigned_file"
        ]
        ref_names = q.video_names(session, (ref.owner_id for ref in refs))
        video_files = [s.file_summary(f) for f in files.files_of_video(session, video_id)]
        # The files table leaves out rejected files until asked for them.
        by_id = {f.id: f for f in video_files if show_all or f.assessment != "rejected"}
        return {
            "video": detail,
            "names": names,
            "source": source,
            "files": [
                by_id[i] for i in browse.video_file_order(session, video_id, listing) if i in by_id
            ],
            "added": q.additions_of_files(session, by_id),
            "file_count": len(video_files),
            "not_rejected_count": sum(f.assessment != "rejected" for f in video_files),
            "rejected_count": sum(f.assessment == "rejected" for f in video_files),
            "show_all": show_all,
            "listing": listing,
            "files_sort_params": {f"files_{k}": v for k, v in sort_params(listing).items()},
            "files_open": any(k in params for k in ("files_sort", "files_dir", "files_show")),
            # Warnings set on the files' origins (docs/DESIGN.md "Origin warnings").
            "flagged": q.origin_warnings_of_files(session, (f.id for f in video_files)),
            "compare": comparison(session, video_files),
            "references": refs,
            "ref_names": ref_names,
            "queue": queue,
            "position": None if queue is None else queue.position(session, video_id),
            "done": None if done_id is None else session.get(Video, done_id),
        }

    context = await read(request, load)
    return render(request, "video.html", user, context)


@router.get("/videos/{video_id}/decided")
async def video_decided(request: Request, video_id: int) -> Response:
    """Where a decision made in the compare queue leads: on to the next video once this one has
    no files left to compare, else back to it.

    An address of its own, which only redirects: were it the video's page that moved on, going
    back to that page would move on again.
    """
    await run_in_threadpool(require_user, request)

    def load(session: Session) -> str:
        queue = queue_param(session, request.query_params.get, VideosToCompare)
        if queue is None:
            return f"/videos/{video_id}"
        position = queue.position(session, video_id)
        if position.waiting or position.next_id is None:
            return queue.item_url(video_id)
        return queue.item_url(position.next_id, done=video_id)

    return see_other(await read(request, load))


async def _edit_video(
    request: Request, form: Form, video_id: int, fields: dict[str, Any]
) -> Response:
    await submit(
        request,
        form,
        kinds.VIDEO_EDIT,
        {"video_id": video_id},
        c.VideoEdit,
        fields,
        lambda session, command: videos.edit_video(session, video_id, command),
    )
    return see_other(local_path(form.get("back"), f"/videos/{video_id}"))


@router.post("/videos/{video_id}/edit")
async def video_edit(request: Request, video_id: int) -> Response:
    _, form = await checked_form(request)
    fields = {
        "name": form.get("name") or "",
        "notes": form.text("notes"),
        "clip_classification": form.get("clip_classification"),
        "source_video_id": form.reference("source_video_id"),
    }
    return await _edit_video(request, form, video_id, fields)


@router.post("/videos/{video_id}/wanted")
async def video_wanted(request: Request, video_id: int) -> Response:
    """Mark the video as not wanted, or as wanted again; nothing else changes."""
    _, form = await checked_form(request)
    fields = {"not_wanted": form.get("not_wanted") == "1"}
    return await _edit_video(request, form, video_id, fields)


def _components(form: Form) -> list[dict[str, Any]]:
    """The component table's rows; rows without a video are ignored."""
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
            raise field_error(
                "components", "video numbers and positions must be whole numbers"
            ) from exc
        entries.append(entry)
    return entries


@router.post("/videos/{video_id}/components")
async def video_components(request: Request, video_id: int) -> Response:
    _, form = await checked_form(request)
    return await _edit_video(request, form, video_id, {"components": _components(form)})


@router.post("/videos/{video_id}/delete")
async def video_delete(request: Request, video_id: int) -> Response:
    _, form = await checked_form(request)
    await submit(
        request,
        form,
        kinds.VIDEO_DELETE,
        {"video_id": video_id},
        c.DeleteCommand,
        {},
        lambda session, command: videos.delete_video(session, video_id, command),
    )
    return see_other("/videos")


@router.post("/videos/{video_id}/keep")
async def video_keep_one(request: Request, video_id: int) -> Response:
    _, form = await checked_form(request)
    keep = form.revisions("keep")
    reject = [f for f in form.revisions("reject") if f["file_id"] != keep[0]["file_id"]]
    if len(keep) != 1:
        raise field_error("keep", "choose one file to keep")
    await submit(
        request,
        form,
        kinds.WEB_KEEP_ONE,
        {"video_id": video_id},
        bulk.KeepOne,
        {"keep": keep[0], "reject": reject},
        lambda session, command: bulk.keep_one(session, video_id, command),
    )
    return see_other(local_path(form.get("back"), f"/videos/{video_id}"))
