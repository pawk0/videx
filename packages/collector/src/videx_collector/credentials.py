"""API-key storage through the OS credential store, with a session-only fallback.

When no usable credential store exists, the key is kept in memory for the current session
only: it is never written to disk or to a plain-text fallback (docs/DESIGN.md "Access and
credentials").
"""

import contextlib
from dataclasses import dataclass

import keyring
import keyring.errors
from keyring.backend import KeyringBackend

SERVICE = "videx-collector"
ACCOUNT = "api-key"


def _usable(backend: KeyringBackend) -> bool:
    priority: object = getattr(backend, "priority", 0)
    if not isinstance(priority, int | float):
        return False
    module = type(backend).__module__
    return priority > 0 and not module.startswith(
        ("keyring.backends.fail", "keyring.backends.null")
    )


@dataclass
class KeyStore:
    """Holds the API key; persists it only when a real credential store is available."""

    session_key: str | None = None
    backend: KeyringBackend | None = None

    def __post_init__(self) -> None:
        if self.backend is None:
            try:
                self.backend = keyring.get_keyring()
            except Exception:  # noqa: BLE001 — a misconfigured backend must not break startup.
                self.backend = None

    @property
    def persistent(self) -> bool:
        return self.backend is not None and _usable(self.backend)

    def load(self) -> str | None:
        if self.session_key is not None:
            return self.session_key
        if not self.persistent or self.backend is None:
            return None
        try:
            return self.backend.get_password(SERVICE, ACCOUNT)
        except keyring.errors.KeyringError:
            return None

    def save(self, key: str) -> bool:
        """Store the key; returns False when it is kept for this session only."""
        self.session_key = key
        if not self.persistent or self.backend is None:
            return False
        try:
            self.backend.set_password(SERVICE, ACCOUNT, key)
        except keyring.errors.KeyringError:
            return False
        return True

    def forget(self) -> None:
        self.session_key = None
        if self.persistent and self.backend is not None:
            with contextlib.suppress(keyring.errors.KeyringError):
                self.backend.delete_password(SERVICE, ACCOUNT)
