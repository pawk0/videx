"""Application factory and command-line entry point."""

import logging
import logging.config
import os
import sys
import uuid
from collections.abc import Awaitable, Callable
from importlib.metadata import PackageNotFoundError, version

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text

from videx_contracts import API_PREFIX
from videx_server.api.v1.common import install_error_handlers
from videx_server.api.v1.routes import router as api_router
from videx_server.config import ConfigError, Settings
from videx_server.db.engine import Database
from videx_server.db.migrate import upgrade
from videx_server.logs import log_requests, logging_config
from videx_server.previews.tokens import TokenSigner
from videx_server.services.context import Services
from videx_server.web.routes import install_web

log = logging.getLogger("videx.server")


def server_version() -> str:
    try:
        return version("videx-server")
    except PackageNotFoundError:
        return "unknown"


def build_services(settings: Settings) -> Services:
    database = Database(settings.database_path)
    log.info("Database %s", settings.database_path.resolve())
    upgrade(database)
    log.info("Database schema is up to date")
    return Services(
        settings=settings,
        database=database,
        signer=TokenSigner(settings.preview_keys, settings.preview_active_kid),
    )


def create_app(services: Services | None = None) -> FastAPI:
    if services is None:
        services = build_services(Settings.from_env(os.environ))
    app = FastAPI(
        title="Videx",
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    app.state.services = services

    @app.middleware("http")  # pyrefly: ignore[partially-unknown-type]
    async def assign_request_id(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request.state.request_id = uuid.uuid4().hex
        return await log_requests(request, call_next)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> JSONResponse:
        """Unauthenticated liveness probe (container health checks): the database answers."""
        with services.database.read() as session:
            session.execute(text("SELECT 1"))
        return JSONResponse({"status": "ok"})

    install_error_handlers(app)
    app.include_router(api_router, prefix=API_PREFIX)
    install_web(app)
    return app


def main() -> None:
    try:
        settings = Settings.from_env(os.environ)
    except ConfigError as exc:
        print(f"videx-server: {exc}", file=sys.stderr)  # noqa: T201 — logging is not configured yet
        raise SystemExit(2) from exc
    logging.config.dictConfig(logging_config(settings.log_level, settings.log_file))
    log.info("Videx server %s starting", server_version())
    if settings.log_file is not None:
        log.info("Logging to %s", settings.log_file.resolve())
    try:
        services = build_services(settings)
    except Exception:
        log.exception("Startup failed")
        raise SystemExit(1) from None
    log.info(
        "Preview signing key %s; naming table version %s",
        settings.preview_active_kid,
        settings.naming.version,
    )
    log.info("Listening on http://%s:%d/", settings.host, settings.port)
    uvicorn.run(
        create_app(services),
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
        log_config=None,  # Configured above; uvicorn's loggers are part of it.
        access_log=False,  # ``log_requests`` logs each request instead.
    )
