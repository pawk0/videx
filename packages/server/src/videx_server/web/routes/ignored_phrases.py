"""The phrases left out of matches and new video names: the list, and adding and removing one."""

from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from videx_server.receipts import kinds
from videx_server.services import ignored_phrases
from videx_server.web.requests import (
    checked_form,
    local_path,
    read,
    require_user,
    see_other,
    services_of,
    submit,
)
from videx_server.web.templating import render

router = APIRouter()


def _page(back: str | None) -> str:
    """The list's address, keeping the page it was opened from."""
    path = local_path(back, "")
    return "/ignored-phrases" + (f"?{urlencode({'back': path})}" if path else "")


@router.get("/ignored-phrases")
async def ignored_phrases_page(request: Request) -> Response:
    user = await run_in_threadpool(require_user, request)
    phrases = await read(request, ignored_phrases.listed)
    back = local_path(request.query_params.get("back"), "")
    return render(request, "ignored_phrases.html", user, {"phrases": phrases, "back": back})


@router.post("/ignored-phrases")
async def ignored_phrase_add(request: Request) -> Response:
    _, form = await checked_form(request)
    services = services_of(request)
    await submit(
        request,
        form,
        kinds.WEB_IGNORED_PHRASE_ADD,
        {},
        ignored_phrases.IgnoredPhraseAdd,
        {"phrase": form.get("phrase") or ""},
        lambda session, command: ignored_phrases.add(session, command, services.now()),
    )
    return see_other(_page(form.get("back")))


@router.post("/ignored-phrases/{phrase_id}/remove")
async def ignored_phrase_remove(request: Request, phrase_id: int) -> Response:
    _, form = await checked_form(request)
    await submit(
        request,
        form,
        kinds.WEB_IGNORED_PHRASE_REMOVE,
        {"phrase_id": phrase_id},
        ignored_phrases.IgnoredPhraseRemove,
        {},
        lambda session, _: ignored_phrases.remove(session, phrase_id),
    )
    return see_other(_page(form.get("back")))
