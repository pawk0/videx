"""Starting a review queue from a list, and going back into one."""

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from videx_server.errors import not_found
from videx_server.web import queues
from videx_server.web.forms import field_error
from videx_server.web.requests import checked_form, read, require_user, see_other, services_of

router = APIRouter()


@router.post("/queues")
async def queue_start(request: Request) -> Response:
    """Save the list's order and open its first item, or the item given as ``start``."""
    _, form = await checked_form(request)
    listed = queues.LISTS.get(form.get("kind") or "")
    if listed is None:
        raise field_error("kind", "unknown list")
    source = listed.parse(form.get)
    first = form.integer("start")
    services = services_of(request)

    def run() -> str:
        with services.database.write() as session:
            queue = queues.start(session, source, services.now())
        if queue is None:  # Everything was decided since the list was shown.
            return source.url
        return queue.item_url(first if first in queue.item_ids else queue.item_ids[0])

    return see_other(await run_in_threadpool(run))


@router.get("/queues/{queue_id}")
async def queue_page(request: Request, queue_id: int) -> Response:
    """The first item of the queue still waiting, or its list when none is."""
    await run_in_threadpool(require_user, request)

    def load(session: Session) -> str:
        queue = queues.load(session, queue_id)
        if queue is None:
            raise not_found("queue", queue_id)
        item_id = queue.first_waiting(session)
        return queue.list_url if item_id is None else queue.item_url(item_id)

    return see_other(await read(request, load))
