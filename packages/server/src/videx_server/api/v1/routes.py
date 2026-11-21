"""Version 1 JSON routes (docs/API.md); thin adapters onto services."""

from collections.abc import Callable
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse
from pydantic import JsonValue, TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from videx_contracts import API_VERSION
from videx_contracts.api import commands as c
from videx_contracts.api import previews as p
from videx_contracts.api.resources import IdentificationRequest
from videx_contracts.common import ASSESSMENTS, CLIP_CLASSIFICATIONS, format_timestamp
from videx_contracts.wire import canonical_value
from videx_server.api.v1.common import (
    RawBody,
    ServicesDep,
    ack_response,
    bool_param,
    check_strict,
    json_response,
    parse_body,
    require_api_key,
    validation_failure,
)
from videx_server.errors import ApiError, validation_error
from videx_server.previews.tokens import peek_payload
from videx_server.receipts.store import command_digest, run_mutation
from videx_server.services import actions, collection, files, origins, reads, renames, videos
from videx_server.services import queries as q
from videx_server.services import serialize as s
from videx_server.services.context import Services
from videx_server.services.plans import Plan, commit, envelope

router = APIRouter(dependencies=[Depends(require_api_key)])

IdPath = Annotated[int, Path(ge=1, le=2**63 - 1)]
Limit = Annotated[int, Query(ge=1, le=reads.MAX_LIMIT)]


def _mutate(
    services: Services,
    kind: str,
    target: dict[str, int],
    command: c.Mutation,
    apply: Callable[[Session], JsonValue],
) -> JSONResponse:
    outcome = run_mutation(
        services.database,
        operation_id=command.operation_id,
        kind=kind,
        digest=command_digest(kind, target, command),
        apply=apply,
    )
    return ack_response(outcome)


def _page(ordering: str, filters: JsonValue, limit: int, cursor: str | None) -> reads.PageRequest:
    return reads.PageRequest(ordering, filters, limit, cursor)


def _one_of(name: str, value: str | None, allowed: tuple[str, ...]) -> str | None:
    if value is not None and value not in allowed:
        raise validation_error(name, f"must be one of {', '.join(allowed)}")
    return value


# ---------------------------------------------------------------- info and reads


@router.get("/server-info")
def server_info(services: ServicesDep) -> JSONResponse:
    return JSONResponse(
        {
            "api_version": API_VERSION,
            "server_time": format_timestamp(services.now()),
            "hash_algorithms": ["blake3"],
            "preview_ttl_seconds": p.PREVIEW_TTL_SECONDS,
            "receipt_retention": "indefinite",
        }
    )


@router.get("/videos")
def list_videos(
    services: ServicesDep,
    q_: Annotated[str | None, Query(alias="q")] = None,
    clip_classification: str | None = None,
    source_missing: str | None = None,
    limit: Limit = reads.DEFAULT_LIMIT,
    cursor: str | None = None,
) -> JSONResponse:
    classification = _one_of("clip_classification", clip_classification, CLIP_CLASSIFICATIONS)
    missing = bool_param("source_missing", source_missing)
    filters: JsonValue = {"q": q_, "clip_classification": classification, "source_missing": missing}
    with services.database.read() as session:
        page = reads.list_videos(
            session, _page("videos.id", filters, limit, cursor), q_, classification, missing
        )
        return json_response(page)


@router.get("/videos/{video_id}")
def get_video(services: ServicesDep, video_id: IdPath) -> JSONResponse:
    with services.database.read() as session:
        return json_response(s.video_detail(session, q.get_video(session, video_id)))


@router.get("/videos/{video_id}/references")
def video_references(
    services: ServicesDep,
    video_id: IdPath,
    limit: Limit = reads.DEFAULT_LIMIT,
    cursor: str | None = None,
) -> JSONResponse:
    with services.database.read() as session:
        page = _page("references", {"video_id": video_id}, limit, cursor)
        return json_response(reads.list_references(session, video_id, page))


@router.get("/files")
def list_files(
    services: ServicesDep,
    q_: Annotated[str | None, Query(alias="q")] = None,
    video_id: Annotated[int | None, Query(ge=1)] = None,
    unassigned: str | None = None,
    assessment: str | None = None,
    provisional: str | None = None,
    origin_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Limit = reads.DEFAULT_LIMIT,
    cursor: str | None = None,
) -> JSONResponse:
    unassigned_flag = bool_param("unassigned", unassigned)
    provisional_flag = bool_param("provisional", provisional)
    _one_of("assessment", assessment, ASSESSMENTS)
    if video_id is not None and unassigned_flag is True:
        raise validation_error("unassigned", "cannot be combined with video_id")
    filters: JsonValue = {
        "q": q_,
        "video_id": video_id,
        "unassigned": unassigned_flag,
        "assessment": assessment,
        "provisional": provisional_flag,
        "origin_id": origin_id,
    }
    with services.database.read() as session:
        page = reads.list_files(
            session,
            _page("files.id", filters, limit, cursor),
            text=q_,
            video_id=video_id,
            unassigned=unassigned_flag,
            assessment=assessment,
            provisional=provisional_flag,
            origin_id=origin_id,
        )
        return json_response(page)


@router.get("/files/{file_id}")
def get_file(services: ServicesDep, file_id: IdPath) -> JSONResponse:
    with services.database.read() as session:
        return json_response(s.file_detail(session, q.get_file(session, file_id)))


@router.get("/files/{file_id}/children")
def file_children(
    services: ServicesDep,
    file_id: IdPath,
    limit: Limit = reads.DEFAULT_LIMIT,
    cursor: str | None = None,
) -> JSONResponse:
    with services.database.read() as session:
        page = _page("children", {"file_id": file_id}, limit, cursor)
        return json_response(reads.list_children(session, file_id, page))


@router.get("/files/{file_id}/rename-events")
def file_rename_events(
    services: ServicesDep,
    file_id: IdPath,
    limit: Limit = reads.DEFAULT_LIMIT,
    cursor: str | None = None,
) -> JSONResponse:
    with services.database.read() as session:
        page = _page("rename-events", {"file_id": file_id}, limit, cursor)
        return json_response(reads.list_rename_events(session, file_id, page))


@router.get("/files/{file_id}/restorable-filenames")
def file_restorable(
    services: ServicesDep,
    file_id: IdPath,
    limit: Limit = reads.DEFAULT_LIMIT,
    cursor: str | None = None,
) -> JSONResponse:
    with services.database.read() as session:
        page = _page("restorable", {"file_id": file_id}, limit, cursor)
        return json_response(reads.list_restorable(session, file_id, page))


@router.get("/identity-hints")
def identity_hints(
    services: ServicesDep,
    hash_prefix: Annotated[str, Query(pattern=r"^[0-9a-f]{8,64}$")],
    video_id: Annotated[int | None, Query(ge=1)] = None,
) -> JSONResponse:
    with services.database.read() as session:
        return json_response(reads.identity_hints(session, hash_prefix))


@router.post("/identifications")
def identifications(body: RawBody, services: ServicesDep) -> JSONResponse:
    request = parse_body(body, IdentificationRequest)
    with services.database.read() as session:
        result = reads.identify(
            session,
            request.fingerprint.full_hash,
            request.fingerprint.byte_size,
            request.filename,
            request.technical.duration_us,
        )
        return json_response(result)


# ---------------------------------------------------------------- videos


@router.post("/videos")
def create_video(body: RawBody, services: ServicesDep) -> JSONResponse:
    command = parse_body(body, c.VideoCreate)
    return _mutate(
        services,
        "video.create.v1",
        {},
        command,
        lambda session: videos.create_video(session, command, services.now()),
    )


@router.patch("/videos/{video_id}")
def edit_video(body: RawBody, services: ServicesDep, video_id: IdPath) -> JSONResponse:
    command = parse_body(body, c.VideoEdit)
    return _mutate(
        services,
        "video.edit.v1",
        {"video_id": video_id},
        command,
        lambda session: videos.edit_video(session, video_id, command),
    )


@router.delete("/videos/{video_id}")
def delete_video(body: RawBody, services: ServicesDep, video_id: IdPath) -> JSONResponse:
    command = parse_body(body, c.DeleteCommand)
    return _mutate(
        services,
        "video.delete.v1",
        {"video_id": video_id},
        command,
        lambda session: videos.delete_video(session, video_id, command),
    )


# ---------------------------------------------------------------- files


@router.post("/files")
def create_file(body: RawBody, services: ServicesDep) -> JSONResponse:
    command = parse_body(body, c.FileCreate)
    return _mutate(
        services,
        "file.create.v1",
        {},
        command,
        lambda session: files.create_file(session, command, services.now()),
    )


@router.patch("/files/{file_id}")
def edit_file(body: RawBody, services: ServicesDep, file_id: IdPath) -> JSONResponse:
    command = parse_body(body, c.FileEdit)
    return _mutate(
        services,
        "file.edit.v1",
        {"file_id": file_id},
        command,
        lambda session: files.edit_file(session, file_id, command),
    )


@router.delete("/files/{file_id}")
def delete_file(body: RawBody, services: ServicesDep, file_id: IdPath) -> JSONResponse:
    command = parse_body(body, c.DeleteCommand)
    return _mutate(
        services,
        "file.delete.v1",
        {"file_id": file_id},
        command,
        lambda session: files.delete_file(session, file_id, command),
    )


@router.post("/files/{file_id}/filenames")
def add_filenames(body: RawBody, services: ServicesDep, file_id: IdPath) -> JSONResponse:
    command = parse_body(body, c.FilenamesAdd)
    return _mutate(
        services,
        "file.filenames.add.v1",
        {"file_id": file_id},
        command,
        lambda session: files.add_filenames(session, file_id, command),
    )


@router.post("/files/{file_id}/assessment")
def set_assessment(body: RawBody, services: ServicesDep, file_id: IdPath) -> JSONResponse:
    command = parse_body(body, c.AssessmentSet)
    return _mutate(
        services,
        "file.assessment.set.v1",
        {"file_id": file_id},
        command,
        lambda session: files.set_assessment(session, file_id, command),
    )


# ---------------------------------------------------------------- origin associations

Owners = Literal["files", "videos"]


def _owner_kind(owners: Owners) -> Literal["file", "video"]:
    return "file" if owners == "files" else "video"


def _owner_target(owners: Owners, owner_id: int, origin_id: int | None = None) -> dict[str, int]:
    target = {f"{_owner_kind(owners)}_id": owner_id}
    if origin_id is not None:
        target["origin_id"] = origin_id
    return target


@router.post("/{owners}/{owner_id}/origins")
def attach_origin(
    body: RawBody, services: ServicesDep, owners: Owners, owner_id: IdPath
) -> JSONResponse:
    owner = _owner_kind(owners)
    command: c.FileOriginAttach | c.VideoOriginAttach
    if owner == "file":
        command = parse_body(body, c.FileOriginAttach)
    else:
        command = parse_body(body, c.VideoOriginAttach)
    return _mutate(
        services,
        f"{owner}.origin.attach.v1",
        _owner_target(owners, owner_id),
        command,
        lambda session: origins.attach(session, owner, owner_id, command, services.now()),
    )


@router.patch("/{owners}/{owner_id}/origins/{origin_id}")
def edit_origin(
    body: RawBody, services: ServicesDep, owners: Owners, owner_id: IdPath, origin_id: IdPath
) -> JSONResponse:
    owner = _owner_kind(owners)
    command = parse_body(body, c.OriginEdit)
    return _mutate(
        services,
        f"{owner}.origin.edit.v1",
        _owner_target(owners, owner_id, origin_id),
        command,
        lambda session: origins.edit(session, owner, owner_id, origin_id, command),
    )


@router.post("/{owners}/{owner_id}/origins/{origin_id}/corrections")
def correct_origin(
    body: RawBody, services: ServicesDep, owners: Owners, owner_id: IdPath, origin_id: IdPath
) -> JSONResponse:
    owner = _owner_kind(owners)
    command = parse_body(body, c.OriginCorrect)
    return _mutate(
        services,
        f"{owner}.origin.correct.v1",
        _owner_target(owners, owner_id, origin_id),
        command,
        lambda session: origins.correct(
            session, owner, owner_id, origin_id, command, services.now()
        ),
    )


@router.delete("/{owners}/{owner_id}/origins/{origin_id}")
def remove_origin(
    body: RawBody, services: ServicesDep, owners: Owners, owner_id: IdPath, origin_id: IdPath
) -> JSONResponse:
    owner = _owner_kind(owners)
    command = parse_body(body, c.OriginRemove)
    return _mutate(
        services,
        f"{owner}.origin.remove.v1",
        _owner_target(owners, owner_id, origin_id),
        command,
        lambda session: origins.remove(session, owner, owner_id, origin_id, command),
    )


@router.post("/files/{file_id}/origins/{origin_id}/filenames")
def origin_filenames(
    body: RawBody, services: ServicesDep, file_id: IdPath, origin_id: IdPath
) -> JSONResponse:
    command = parse_body(body, c.OriginFilenames)
    return _mutate(
        services,
        "file.origin.filenames.v1",
        {"file_id": file_id, "origin_id": origin_id},
        command,
        lambda session: origins.change_filenames(session, file_id, origin_id, command),
    )


# ---------------------------------------------------------------- collection


@router.post("/collections")
def save_collection(body: RawBody, services: ServicesDep) -> JSONResponse:
    command = parse_body(body, p.CollectionSave)
    token = command.preview_token

    def apply(session: Session) -> JsonValue:
        if token is None:
            return collection.save_unreviewed(session, command, services.now)
        planner = collection.planner_from_claims(services.now)

        def checked(session: Session, claims: dict[str, JsonValue]) -> Plan:
            collection.check_token_matches(claims, command.collection())
            return planner(session, claims)

        return commit(services.signer, session, token, "collection", services.now(), checked)

    return _mutate(services, "collection.save.v1", {}, command, apply)


@router.post("/collection-previews")
def collection_preview(body: RawBody, services: ServicesDep) -> JSONResponse:
    request = parse_body(body, p.CollectionPreviewRequest)
    now = services.now()
    with services.database.read() as session:
        plan = collection.plan_collection(
            session, request.collection, request.complete_file_id, request.resolutions, services.now
        )
    return json_response(
        envelope(
            services.signer,
            plan,
            now,
            collection.preview_parameters(request),
            [canonical_value(r) for r in request.resolutions],
        )
    )


# ---------------------------------------------------------------- database actions

_ACTION_ADAPTER: TypeAdapter[p.ActionPreviewRequest] = TypeAdapter(p.ActionPreviewRequest)


@router.post("/action-previews")
def action_preview(body: RawBody, services: ServicesDep) -> JSONResponse:
    raw = check_strict(body)
    try:
        request = _ACTION_ADAPTER.validate_json(raw)
    except ValidationError as exc:
        raise validation_failure(exc) from exc
    actions.no_resolutions_expected(request)
    now = services.now()
    with services.database.read() as session:
        plan = actions.plan_action(session, request, services.now)
    return json_response(
        envelope(
            services.signer,
            plan,
            now,
            actions.request_parameters(request),
            [canonical_value(r) for r in request.resolutions],
        )
    )


@router.post("/actions")
def run_action(body: RawBody, services: ServicesDep) -> JSONResponse:
    command = parse_body(body, p.ActionCommit)
    try:
        action = peek_payload(command.preview_token).get("action")
    except ApiError:
        action = None
    kind = p.ACTION_KINDS.get(action) if isinstance(action, str) else None
    if kind is None:
        raise ApiError(400, "invalid_preview_token", "The preview token is invalid.")
    assert isinstance(action, str)

    def planner(session: Session, claims: dict[str, JsonValue]) -> Plan:
        return actions.plan_action(session, actions.request_from_claims(claims), services.now)

    return _mutate(
        services,
        kind,
        {},
        command,
        lambda session: commit(
            services.signer, session, command.preview_token, action, services.now(), planner
        ),
    )


# ---------------------------------------------------------------- renames


@router.post("/rename-previews")
def rename_preview(body: RawBody, services: ServicesDep) -> JSONResponse:
    request = parse_body(body, p.RenamePreviewRequest)
    now = services.now()
    with services.database.read() as session:
        plan = renames.plan_rename(session, request, services.settings.naming)
    return json_response(
        envelope(services.signer, plan, now, renames.rename_parameters(request), [])
    )


@router.post("/rename-checks")
def rename_check(body: RawBody, services: ServicesDep) -> JSONResponse:
    request = parse_body(body, p.RenameCheckRequest)
    with services.database.read() as session:
        result = renames.check_rename(
            session,
            services.signer,
            services.settings.naming,
            request.preview_token,
            services.now(),
        )
    return JSONResponse(result)


@router.post("/rename-reports")
def rename_report(body: RawBody, services: ServicesDep) -> JSONResponse:
    command = parse_body(body, p.RenameReport)
    return _mutate(
        services,
        "file.rename.report.v1",
        {},
        command,
        lambda session: renames.record_report(session, services.signer, command),
    )
