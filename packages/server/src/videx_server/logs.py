"""Logging setup shared by the server and uvicorn (docs/DEPLOYMENT.md "Logging").

Everything goes to stderr; ``VIDEX_LOG_FILE`` adds a size-rotated file. The server logs one
line per request (method, path without the query string, status, duration, request ID),
startup details, rejected credentials, and unhandled errors. It never logs request bodies,
query strings, API keys, cookies, or tokens.
"""

import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import Request, Response

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
LOG_FILE_BACKUPS = 5

http_log = logging.getLogger("videx.http")
auth_log = logging.getLogger("videx.auth")


def logging_config(level: str = "INFO", log_file: Path | None = None) -> dict[str, Any]:
    """A ``logging.config.dictConfig`` mapping; also passed to uvicorn as ``log_config``."""
    handlers: dict[str, Any] = {
        "stderr": {
            "class": "logging.StreamHandler",
            "formatter": "plain",
            "stream": "ext://sys.stderr",
        }
    }
    if log_file is not None:
        handlers["file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "formatter": "plain",
            "filename": str(log_file),
            "maxBytes": LOG_FILE_MAX_BYTES,
            "backupCount": LOG_FILE_BACKUPS,
            "encoding": "utf-8",
        }
    names = list(handlers)
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"plain": {"format": LOG_FORMAT}},
        "handlers": handlers,
        "loggers": {
            "videx": {"handlers": names, "level": level, "propagate": False},
            "uvicorn": {"handlers": names, "level": level, "propagate": False},
            # Requests are logged by ``log_requests``, with the request ID and duration.
            "uvicorn.access": {"handlers": [], "level": "WARNING", "propagate": False},
            "alembic": {"handlers": names, "level": "WARNING", "propagate": False},
        },
    }


def client_address(request: Request) -> str:
    """The peer address (the original client when forwarded headers are trusted)."""
    return request.client.host if request.client is not None else "-"


async def log_requests(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Middleware: one line per request and an ``X-Request-ID`` response header."""
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        _log_request(request, 500, started)
        raise
    response.headers["X-Request-ID"] = request.state.request_id
    _log_request(request, response.status_code, started)
    return response


def _log_request(request: Request, status: int, started: float) -> None:
    path = request.url.path
    if (path.startswith("/static/") or path == "/healthz") and status < 400:
        level = logging.DEBUG
    else:
        level = logging.WARNING if status >= 500 else logging.INFO
    http_log.log(
        level,
        "%s %s %s %d %.0fms id=%s",
        client_address(request),
        request.method,
        request.url.path,
        status,
        (time.perf_counter() - started) * 1000,
        getattr(request.state, "request_id", "-"),
    )
