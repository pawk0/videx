"""Server configuration from environment variables (docs/DEPLOYMENT.md "Configuration").

Required:

- ``VIDEX_API_KEY``: collector and browser key, at least 32 characters; or
  ``VIDEX_API_KEY_FILE``: a file holding it (e.g. a Docker secret), trailing newline ignored.
- ``VIDEX_PREVIEW_ACTIVE_KID``: key ID used to sign new preview tokens.
- ``VIDEX_PREVIEW_KEYS_FILE``: JSON map of key ID to base64 secret (at least 32 bytes).

Optional:

- ``VIDEX_DATABASE`` (``videx.sqlite3``): SQLite database file.
- ``VIDEX_HOST`` (``127.0.0.1``) and ``VIDEX_PORT`` (``8000``): listening address.
- ``VIDEX_NAMING_CONFIG``: JSON resolution table replacing the built-in one.
- ``VIDEX_FORWARDED_ALLOW_IPS`` (``127.0.0.1``): proxies trusted for forwarded headers.
- ``VIDEX_COOKIE_SECURE`` (``auto``): ``auto`` follows the request scheme; or ``true``/``false``.
- ``VIDEX_LOG_LEVEL`` (``INFO``): ``DEBUG``, ``INFO``, ``WARNING``, or ``ERROR``.
- ``VIDEX_LOG_FILE``: also write logs to this file, rotated at 10 MB (five old files kept).
"""

import base64
import binascii
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

from videx_server.logs import LOG_LEVELS
from videx_server.naming.config import DEFAULT_NAMING, NamingConfig, load_naming_config

MIN_API_KEY_LENGTH = 32
MIN_PREVIEW_SECRET_BYTES = 32


class ConfigError(ValueError):
    """Startup must fail: the configuration is missing or invalid."""


type CookieSecure = Literal["auto", "true", "false"]


@dataclass(frozen=True)
class Settings:
    api_key: str = field(repr=False)
    preview_active_kid: str
    preview_keys: Mapping[str, bytes] = field(repr=False)
    database_path: Path = Path("videx.sqlite3")
    host: str = "127.0.0.1"
    port: int = 8000
    naming: NamingConfig = DEFAULT_NAMING
    forwarded_allow_ips: str = "127.0.0.1"
    cookie_secure: CookieSecure = "auto"
    log_level: str = "INFO"
    log_file: Path | None = None

    def __post_init__(self) -> None:
        if len(self.api_key) < MIN_API_KEY_LENGTH:
            raise ConfigError(f"VIDEX_API_KEY must be at least {MIN_API_KEY_LENGTH} characters")
        if self.preview_active_kid not in self.preview_keys:
            raise ConfigError("VIDEX_PREVIEW_ACTIVE_KID does not name a key in the keys file")
        for kid, secret in self.preview_keys.items():
            if not kid or "." in kid:
                raise ConfigError("preview key IDs must be nonempty and must not contain '.'")
            if len(secret) < MIN_PREVIEW_SECRET_BYTES:
                raise ConfigError(f"preview key {kid!r} must be at least 32 bytes")
        if not 0 < self.port < 65536:
            raise ConfigError("VIDEX_PORT must be a TCP port number")
        if self.log_level not in LOG_LEVELS:
            raise ConfigError(f"VIDEX_LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        def required(name: str) -> str:
            value = env.get(name, "")
            if not value:
                raise ConfigError(f"{name} is required")
            return value

        api_key = read_api_key(env)
        keys = load_preview_keys(Path(required("VIDEX_PREVIEW_KEYS_FILE")))
        try:
            port = int(env.get("VIDEX_PORT", "8000"))
        except ValueError as exc:
            raise ConfigError("VIDEX_PORT must be an integer") from exc
        naming = DEFAULT_NAMING
        if naming_path := env.get("VIDEX_NAMING_CONFIG"):
            try:
                naming = load_naming_config(Path(naming_path))
            except (OSError, ValueError) as exc:
                raise ConfigError(f"VIDEX_NAMING_CONFIG: {exc}") from exc
        cookie_secure = env.get("VIDEX_COOKIE_SECURE", "auto")
        if cookie_secure not in ("auto", "true", "false"):
            raise ConfigError("VIDEX_COOKIE_SECURE must be auto, true, or false")
        log_file = env.get("VIDEX_LOG_FILE")
        if log_file and not Path(log_file).parent.is_dir():
            raise ConfigError("VIDEX_LOG_FILE must be in an existing directory")
        return cls(
            api_key=api_key,
            preview_active_kid=required("VIDEX_PREVIEW_ACTIVE_KID"),
            preview_keys=keys,
            database_path=Path(env.get("VIDEX_DATABASE", "videx.sqlite3")),
            host=env.get("VIDEX_HOST", "127.0.0.1"),
            port=port,
            naming=naming,
            forwarded_allow_ips=env.get("VIDEX_FORWARDED_ALLOW_IPS", "127.0.0.1"),
            cookie_secure=cookie_secure,
            log_level=env.get("VIDEX_LOG_LEVEL", "INFO").upper(),
            log_file=Path(log_file) if log_file else None,
        )


def read_api_key(env: Mapping[str, str]) -> str:
    value = env.get("VIDEX_API_KEY", "")
    key_file = env.get("VIDEX_API_KEY_FILE", "")
    if value and key_file:
        raise ConfigError("set only one of VIDEX_API_KEY and VIDEX_API_KEY_FILE")
    if not key_file:
        if not value:
            raise ConfigError("VIDEX_API_KEY or VIDEX_API_KEY_FILE is required")
        return value
    try:
        return Path(key_file).read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as exc:
        raise ConfigError(f"VIDEX_API_KEY_FILE could not be read: {exc}") from exc


def load_preview_keys(path: Path) -> dict[str, bytes]:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"VIDEX_PREVIEW_KEYS_FILE could not be read: {exc}") from exc
    if not isinstance(raw, dict) or not raw:
        raise ConfigError("VIDEX_PREVIEW_KEYS_FILE must be a nonempty JSON object")
    keys: dict[str, bytes] = {}
    for kid, encoded in cast(dict[object, object], raw).items():
        if not isinstance(kid, str) or not isinstance(encoded, str):
            raise ConfigError("preview keys must map key IDs to base64 strings")
        try:
            keys[kid] = base64.b64decode(encoded, validate=True)
        except binascii.Error as exc:
            raise ConfigError(f"preview key {kid!r} is not valid base64") from exc
    return keys
