"""API-key checks, browser sessions, and CSRF tokens (docs/API.md section 2)."""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.orm import Session

from videx_server.db.models import BrowserSession

SESSION_LIFETIME = timedelta(days=7)
GENERATION_LABEL = b"videx-session-generation-v1"
CSRF_LABEL = b"videx-csrf-v1:"
PREAUTH_CSRF_LABEL = b"videx-preauth-csrf-v1:"


def keys_match(submitted: str, configured: str) -> bool:
    """Constant-time comparison of a submitted API key with the configured key."""
    return hmac.compare_digest(submitted.encode("utf-8"), configured.encode("utf-8"))


def credential_generation(api_key: str) -> str:
    return hmac.new(api_key.encode("utf-8"), GENERATION_LABEL, hashlib.sha256).hexdigest()


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def new_random_token() -> str:
    return secrets.token_urlsafe(32)


def create_session(session: Session, api_key: str, now: datetime) -> str:
    """Store a new session and return the raw token for the cookie; the raw token is not kept."""
    token = new_random_token()
    session.add(
        BrowserSession(
            token_digest=token_digest(token),
            credential_generation=credential_generation(api_key),
            created_at=now,
            expires_at=now + SESSION_LIFETIME,
        )
    )
    # Opportunistic cleanup; expiry is enforced on every request regardless.
    session.execute(delete(BrowserSession).where(BrowserSession.expires_at <= now))
    return token


def session_is_valid(session: Session, token: str, api_key: str, now: datetime) -> bool:
    record = session.get(BrowserSession, token_digest(token))
    if record is None or record.expires_at <= now:
        return False
    return hmac.compare_digest(record.credential_generation, credential_generation(api_key))


def revoke_session(session: Session, token: str) -> None:
    session.execute(
        delete(BrowserSession).where(BrowserSession.token_digest == token_digest(token))
    )


def _csrf(api_key: str, label: bytes, value: str) -> str:
    return hmac.new(
        api_key.encode("utf-8"), label + value.encode("ascii"), hashlib.sha256
    ).hexdigest()


def session_csrf_token(api_key: str, session_token: str) -> str:
    return _csrf(api_key, CSRF_LABEL, token_digest(session_token))


def preauth_csrf_token(api_key: str, preauth_value: str) -> str:
    return _csrf(api_key, PREAUTH_CSRF_LABEL, token_digest(preauth_value))


def csrf_matches(expected: str, submitted: str) -> bool:
    return hmac.compare_digest(expected.encode("ascii"), submitted.encode("utf-8", "replace"))
