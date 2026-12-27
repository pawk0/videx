"""The search box in the header: its suggestions, and the page it submits to."""

from fastapi import APIRouter, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from videx_server.services import search
from videx_server.web.listings import sort_params
from videx_server.web.requests import read, require_user, see_other
from videx_server.web.templating import query_url, render

router = APIRouter()

# How many records of each kind to show, while typing and on the page.
SUGGESTED = 5
LISTED = 25


async def _results(request: Request, limit: int) -> search.Results:
    text = request.query_params.get("q") or ""
    return await read(request, lambda session: search.search(session, text, limit))


def _context(results: search.Results) -> dict[str, object]:
    return {
        "results": results,
        "list_urls": {
            group.kind: query_url(
                f"/{group.kind}", {"q": results.text, **sort_params(group.listing)}
            )
            for group in results.groups
        },
    }


@router.get("/search")
async def search_page(request: Request) -> Response:
    """Everything found, or the record itself when there is only one."""
    user = await run_in_threadpool(require_user, request)
    results = await _results(request, LISTED)
    if results.only is not None:
        kind, record_id = results.only
        return see_other(f"/{kind}/{record_id}")
    return render(request, "search.html", user, _context(results))


@router.get("/search/suggestions")
async def search_suggestions(request: Request) -> Response:
    """The first few finds, as an HTML fragment for htmx."""
    await run_in_threadpool(require_user, request)
    return render(request, "_search_picks.html", None, _context(await _results(request, SUGGESTED)))
