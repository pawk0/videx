"""Signing in with the API key, and out."""

from fastapi import APIRouter, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from videx_server.auth import credentials as cred
from videx_server.errors import ApiError
from videx_server.logs import auth_log, client_address
from videx_server.web.forms import read_form
from videx_server.web.requests import see_other, services_of
from videx_server.web.session import (
    PREAUTH_COOKIE,
    SESSION_COOKIE,
    cookie_secure,
    preauth_value,
    set_preauth_cookie,
    set_session_cookie,
)
from videx_server.web.templating import render

router = APIRouter()


@router.get("/sign-in")
async def sign_in_page(request: Request) -> Response:
    services = services_of(request)
    value = preauth_value(request) or cred.new_random_token()
    response = render(
        request,
        "sign_in.html",
        None,
        {"csrf_token": cred.preauth_csrf_token(services.settings.api_key, value)},
    )
    set_preauth_cookie(response, value, cookie_secure(services, request))
    return response


@router.post("/sign-in")
async def sign_in(request: Request) -> Response:
    services = services_of(request)
    form = await read_form(request)
    value = preauth_value(request)
    expected = cred.preauth_csrf_token(services.settings.api_key, value) if value else ""
    if not value or not cred.csrf_matches(expected, form.get("csrf_token") or ""):
        raise ApiError(403, "csrf_failed", "The sign-in form expired; reload it and try again.")
    if not cred.keys_match(form.get("api_key") or "", services.settings.api_key):
        auth_log.warning("Rejected browser sign-in from %s", client_address(request))
        return render(
            request,
            "sign_in.html",
            None,
            {"csrf_token": expected, "error": "The key is not valid."},
            status=401,
        )

    def create() -> str:
        with services.database.write() as session:
            return cred.create_session(session, services.settings.api_key, services.now())

    token = await run_in_threadpool(create)
    response = see_other("/")
    set_session_cookie(response, token, cookie_secure(services, request))
    response.delete_cookie(PREAUTH_COOKIE, path="/")
    return response


@router.post("/sign-out")
async def sign_out(request: Request) -> Response:
    services = services_of(request)
    form = await read_form(request)
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        expected = cred.session_csrf_token(services.settings.api_key, token)
        if not cred.csrf_matches(expected, form.get("csrf_token") or ""):
            raise ApiError(403, "csrf_failed", "The form expired; reload the page and try again.")

        def revoke() -> None:
            with services.database.write() as session:
                cred.revoke_session(session, token)

        await run_in_threadpool(revoke)
    response = see_other("/sign-in")
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response
