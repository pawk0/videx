"""Application factory and command-line entry point."""

import os
import sys
import uuid
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response

from videx_contracts import API_PREFIX
from videx_server.api.v1.common import install_error_handlers
from videx_server.api.v1.routes import router as api_router
from videx_server.config import ConfigError, Settings
from videx_server.db.engine import Database
from videx_server.db.migrate import upgrade
from videx_server.previews.tokens import TokenSigner
from videx_server.services.context import Services
from videx_server.web.routes import install_web


def build_services(settings: Settings) -> Services:
    database = Database(settings.database_path)
    upgrade(database)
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
        return await call_next(request)

    install_error_handlers(app)
    app.include_router(api_router, prefix=API_PREFIX)
    install_web(app)
    return app


def main() -> None:
    import uvicorn

    try:
        settings = Settings.from_env(os.environ)
    except ConfigError as exc:
        print(f"videx-server: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    uvicorn.run(
        create_app(build_services(settings)),
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
    )
