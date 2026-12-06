"""Settings, the app, and the ``videx-server`` command (docs/DEPLOYMENT.md "Configuration").

Settings come from the environment:

- ``VIDEX_API_KEY`` (at least 32 characters), or ``VIDEX_API_KEY_FILE`` holding it.
- ``VIDEX_DATABASE`` (``videx.sqlite3``), ``VIDEX_HOST`` (``127.0.0.1``), ``VIDEX_PORT`` (``8000``).
- ``VIDEX_FORWARDED_ALLOW_IPS`` (``127.0.0.1``): proxies trusted for the client address and scheme.
- ``VIDEX_LOG_LEVEL`` (``info``).
"""

import os
import sys
from collections.abc import Mapping
from pathlib import Path

import uvicorn
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from videx.server import api, web, web_files, web_videos
from videx.server.catalog import MissingError, RefusedError
from videx.server.context import Videx
from videx.server.db import open_catalog
from videx.server.web import render

_ROUTERS = (api.router, web.public, web.router, web_videos.router, web_files.router)


class Settings(BaseModel):
    api_key: str = Field(min_length=32, repr=False)
    database: Path = Path("videx.sqlite3")
    host: str = "127.0.0.1"
    port: int = Field(8000, gt=0, lt=65536)
    forwarded_allow_ips: str = "127.0.0.1"
    log_level: str = "info"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        values = {
            k.removeprefix("VIDEX_").lower(): v for k, v in env.items() if k.startswith("VIDEX_")
        }
        if key_file := values.pop("api_key_file", None):
            values["api_key"] = Path(key_file).read_text(encoding="utf-8").rstrip("\r\n")
        return cls.model_validate(values)


def _refused(request: Request, error: Exception) -> Response:
    status = 404 if isinstance(error, MissingError) else 409
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": str(error)}, status_code=status)
    return render(request, "error.html", status, message=str(error))


def _invalid(request: Request, error: Exception) -> Response:
    assert isinstance(error, RequestValidationError)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": jsonable_encoder(error.errors())}, status_code=422)
    problems = "; ".join(f"{'.'.join(map(str, e['loc'][1:]))}: {e['msg']}" for e in error.errors())
    return render(request, "error.html", 422, message=f"The form has a mistake: {problems}.")


def create_app(settings: Settings) -> Videx:
    app = Videx(open_catalog(settings.database), settings.api_key)
    for router in _ROUTERS:
        app.include_router(router)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    app.add_exception_handler(RefusedError, _refused)
    app.add_exception_handler(RequestValidationError, _invalid)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


def main() -> None:
    try:
        settings = Settings.from_env(os.environ)
    except (OSError, ValidationError) as error:
        sys.exit(f"videx-server: the settings are not usable:\n{error}")
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
        log_level=settings.log_level.lower(),
    )
