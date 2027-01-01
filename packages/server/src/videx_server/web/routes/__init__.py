"""Server-rendered browser catalog (Jinja templates, progressively enhanced with HTMX).

Form adapters build the same typed commands as the JSON API and run them through the same
services and receipts (``videx_server.web.requests``).
"""

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from videx_server.errors import ApiError
from videx_server.web.requests import SignInRequired, see_other, services_of
from videx_server.web.routes import (
    actions,
    catalog,
    files,
    identify,
    ignored_phrases,
    origins,
    queues,
    search,
    sign_in,
    videos,
)
from videx_server.web.session import current_user
from videx_server.web.templating import HERE, render

router = APIRouter(include_in_schema=False)
for part in (
    sign_in,
    catalog,
    videos,
    files,
    identify,
    origins,
    ignored_phrases,
    actions,
    queues,
    search,
):
    router.include_router(part.router)


def html_error(request: Request, error: ApiError) -> Response:
    user = current_user(services_of(request), request)
    return render(request, "error.html", user, {"error": error}, status=error.status)


def install_web(app: FastAPI) -> None:
    async def on_sign_in_required(request: Request, exc: Exception) -> Response:
        del request, exc
        return see_other("/sign-in")

    app.add_exception_handler(SignInRequired, on_sign_in_required)
    app.state.html_error = html_error
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.include_router(router)
