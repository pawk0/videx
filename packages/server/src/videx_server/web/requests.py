"""What browser routes share: the signed-in user, reads, redirects, and form submissions.

A submitted form becomes the same typed command as in the JSON API, and runs through the same
services and receipts. Every state-changing form carries a CSRF token and an operation ID
generated when the form was rendered, so an uncertain resubmission is safe.
"""

from collections.abc import Callable
from typing import Any

from fastapi import Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from videx_contracts.api import commands as c
from videx_server.receipts.store import MutationOutcome
from videx_server.services.context import Services
from videx_server.web.forms import Form, build, read_form
from videx_server.web.session import BrowserUser, current_user, require_csrf


def services_of(request: Request) -> Services:
    services: Services = request.app.state.services
    return services


class SignInRequired(Exception):
    pass


def require_user(request: Request) -> BrowserUser:
    user = current_user(services_of(request), request)
    if user is None:
        raise SignInRequired
    return user


async def checked_form(request: Request) -> tuple[BrowserUser, Form]:
    user = await run_in_threadpool(require_user, request)
    form = await read_form(request)
    require_csrf(user, form.get("csrf_token"))
    return user, form


def see_other(location: str) -> RedirectResponse:
    """A 303 to a path on this site (home if ``location`` would lead anywhere else)."""
    return RedirectResponse(local_path(location, "/"), status_code=303)


def local_path(value: str | None, default: str) -> str:
    """``value`` when it is a path on this site, else ``default``.

    Redirects and Back links take their target from form fields, so it must not lead
    off-site. Browsers read a backslash as a slash and drop tabs and newlines, and treat
    "//host" and "///host" as another host, so any of those is refused, as is anything that does
    not start with a slash, such as a full address. The value is not parsed: that fails on some.
    """
    if not value or "\\" in value or any(ch < " " or ch == "\x7f" for ch in value):
        return default
    if not value.startswith("/") or value.startswith("//"):
        return default
    return value


async def read[T](request: Request, fn: Callable[[Session], T]) -> T:
    services = services_of(request)

    def run() -> T:
        with services.database.read() as session:
            return fn(session)

    return await run_in_threadpool(run)


async def submit[M: c.Mutation](
    request: Request,
    form: Form,
    kind: str,
    target: dict[str, int],
    model: type[M],
    fields: dict[str, Any],
    apply: Callable[[Session, M], BaseModel],
) -> MutationOutcome:
    """Build a ``model`` command from ``fields`` and apply it once (``Services.mutate``).

    The form's own operation ID joins the fields, and for a command that takes one, the
    revision the page showed."""
    data = {"operation_id": form.get("operation_id") or "", **fields}
    if issubclass(model, c.RevisionedMutation):
        data["expected_revision"] = form.integer("expected_revision")
    command = build(model, data)
    return await run_in_threadpool(
        services_of(request).mutate,
        kind,
        target,
        command,
        lambda session: apply(session, command),
    )
