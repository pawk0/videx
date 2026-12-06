"""The collector's JSON API under ``/api`` (docs/DESIGN.md "Collector API").

Every route needs ``Authorization: Bearer <key>``. Retrying is always safe: collecting is an
upsert by fingerprint and a rename report is keyed by its event ID, so a lost response never
duplicates anything.
"""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response

from videx.server import catalog
from videx.server.context import App, Tx, server_version
from videx.wire import (
    MAX_BATCH,
    CollectRequest,
    CollectResponse,
    FilesResponse,
    RenamePlanRequest,
    RenamePlanResponse,
    RenameReport,
    ServerInfo,
)


def _authorized(app: App, authorization: Annotated[str, Header()] = "") -> None:
    scheme, _, key = authorization.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(key.encode(), app.api_key.encode()):
        raise HTTPException(401, "A valid API key is required.")


router = APIRouter(prefix="/api", dependencies=[Depends(_authorized)])


@router.get("/info")
def info() -> ServerInfo:
    return ServerInfo(version=server_version())


@router.post("/collect")
def collect(request: CollectRequest, session: Tx) -> CollectResponse:
    return CollectResponse(items=catalog.collect(session, request))


@router.get("/files")
def files(
    session: Tx, ids: Annotated[list[int], Query(alias="id", max_length=MAX_BATCH)]
) -> FilesResponse:
    return FilesResponse(items=catalog.file_infos(session, ids))


@router.post("/rename-plan")
def rename_plan(request: RenamePlanRequest, session: Tx) -> RenamePlanResponse:
    plan = catalog.rename_plan(session, request.fingerprint, request.filename)
    return RenamePlanResponse(plan=plan)


@router.post("/renames", status_code=204)
def renames(report: RenameReport, session: Tx) -> Response:
    catalog.report_rename(session, report)
    return Response(status_code=204)
