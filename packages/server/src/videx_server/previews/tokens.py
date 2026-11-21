"""Signed preview tokens and execution permits (docs/API.md section 7).

Format: ``vx1.<kid>.<payload>.<signature>``; payload is unpadded base64url canonical JSON and
the signature is unpadded base64url HMAC-SHA-256 over the ASCII bytes ``vx1.<kid>.<payload>``.
Tokens are signed, not encrypted, and must never be logged.
"""

import base64
import binascii
import hashlib
import hmac
from collections.abc import Mapping

from pydantic import JsonValue

from videx_server.errors import ApiError
from videx_server.receipts.canonical import canonical_json, parse_strict_json

TOKEN_VERSION = "vx1"  # noqa: S105 — a format tag, not a secret


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    if not text or any(c not in _B64_ALPHABET for c in text):
        raise ValueError("invalid base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except binascii.Error as exc:
        raise ValueError("invalid base64url") from exc


_B64_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def invalid_token(message: str = "The preview token is invalid.") -> ApiError:
    return ApiError(400, "invalid_preview_token", message)


def _split(token: str) -> tuple[str, str, str, str]:
    parts = token.split(".")
    if len(parts) != 4 or parts[0] != TOKEN_VERSION:
        raise invalid_token()
    return parts[0], parts[1], parts[2], parts[3]


def _decode_payload(encoded: str) -> dict[str, JsonValue]:
    try:
        value = parse_strict_json(_b64decode(encoded))
    except ValueError as exc:  # JsonInputError is a ValueError
        raise invalid_token() from exc
    if not isinstance(value, dict):
        raise invalid_token()
    return value


def peek_payload(token: str) -> dict[str, JsonValue]:
    """Structurally decode a token WITHOUT verifying it. Never use this for authorization."""
    _, _, payload, _ = _split(token)
    return _decode_payload(payload)


class TokenSigner:
    def __init__(self, keys: Mapping[str, bytes], active_kid: str) -> None:
        if active_kid not in keys:
            raise ValueError("active key ID is not configured")
        self._keys = dict(keys)
        self._active_kid = active_kid

    def _signature(self, kid: str, payload: str) -> bytes:
        message = f"{TOKEN_VERSION}.{kid}.{payload}".encode("ascii")
        return hmac.new(self._keys[kid], message, hashlib.sha256).digest()

    def sign(self, payload: Mapping[str, JsonValue]) -> str:
        encoded = _b64encode(canonical_json(dict(payload)))
        signature = _b64encode(self._signature(self._active_kid, encoded))
        return f"{TOKEN_VERSION}.{self._active_kid}.{encoded}.{signature}"

    def verify(self, token: str, purpose: str) -> dict[str, JsonValue]:
        """Check version, key ID, signature, and purpose; expiry is checked by callers."""
        _, kid, payload, signature = _split(token)
        if kid not in self._keys:
            raise invalid_token()
        try:
            provided = _b64decode(signature)
        except ValueError as exc:
            raise invalid_token() from exc
        if not hmac.compare_digest(provided, self._signature(kid, payload)):
            raise invalid_token()
        claims = _decode_payload(payload)
        if claims.get("purpose") != purpose:
            raise invalid_token("The token was not issued for this purpose.")
        return claims
