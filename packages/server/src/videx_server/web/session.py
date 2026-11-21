"""Browser session cookie and CSRF handling (docs/API.md section 2)."""

from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import Response

from videx_server.auth import credentials as cred
from videx_server.errors import ApiError
from videx_server.services.context import Services

SESSION_COOKIE = "videx_session"
PREAUTH_COOKIE = "videx_preauth"
PREAUTH_MAX_AGE = 3600


@dataclass(frozen=True, slots=True)
class BrowserUser:
    token: str
    csrf_token: str


def cookie_secure(services: Services, request: Request) -> bool:
    setting = services.settings.cookie_secure
    if setting == "auto":
        return request.url.scheme == "https"
    return setting == "true"


def current_user(services: Services, request: Request) -> BrowserUser | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    with services.database.read() as session:
        valid = cred.session_is_valid(session, token, services.settings.api_key, services.now())
    if not valid:
        return None
    return BrowserUser(token, cred.session_csrf_token(services.settings.api_key, token))


def require_csrf(user: BrowserUser, submitted: str | None) -> None:
    if not submitted or not cred.csrf_matches(user.csrf_token, submitted):
        raise ApiError(403, "csrf_failed", "The form expired; reload the page and try again.")


def preauth_value(request: Request) -> str | None:
    value = request.cookies.get(PREAUTH_COOKIE)
    return value or None


def set_session_cookie(response: Response, token: str, secure: bool) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(cred.SESSION_LIFETIME.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


def set_preauth_cookie(response: Response, value: str, secure: bool) -> None:
    response.set_cookie(
        PREAUTH_COOKIE,
        value,
        max_age=PREAUTH_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )
