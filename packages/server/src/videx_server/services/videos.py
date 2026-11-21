"""Video commands: create, edit (including components and clip source), delete."""

from datetime import datetime

from pydantic import JsonValue
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from videx_contracts.api.commands import ComponentInput, DeleteCommand, VideoCreate, VideoEdit
from videx_server.db.models import File, Video, VideoComponent
from videx_server.errors import ApiError, invalid_state, not_found
from videx_server.services import graph
from videx_server.services import queries as q
from videx_server.services.context import bump


def _require_video(session: Session, video_id: int, field: str) -> None:
    if session.get(Video, video_id) is None:
        raise invalid_state(f"{field} refers to a missing video.", {"field": field, "id": video_id})


def _check_source(classification: str, source_video_id: int | None, video_id: int | None) -> None:
    if source_video_id is not None and classification != "clip":
        raise invalid_state(
            "A source video requires clip classification; clear the source explicitly.",
            {"source_video_id": source_video_id},
        )
    if source_video_id is not None and source_video_id == video_id:
        raise ApiError(409, "cycle_detected", "A video cannot be its own source.", {})


def create_video(session: Session, command: VideoCreate, now: datetime) -> JsonValue:
    from videx_server.services.origins import attach_video_origin

    _check_source(command.clip_classification, command.source_video_id, None)
    if command.source_video_id is not None:
        _require_video(session, command.source_video_id, "source_video_id")
    for component in command.components:
        _require_video(session, component.component_video_id, "components")
    video = Video(
        name=command.name,
        notes=command.notes,
        clip_classification=command.clip_classification,
        source_video_id=command.source_video_id,
        revision=1,
    )
    session.add(video)
    session.flush()
    for component in command.components:
        session.add(
            VideoComponent(
                video_id=video.id,
                component_video_id=component.component_video_id,
                position=component.position,
                notes=component.notes,
            )
        )
    for origin in command.origins:
        attach_video_origin(session, video.id, origin, now)
    session.flush()
    # A new video has no incoming edges, so no cycle is possible; check anyway for safety.
    graph.ensure_acyclic(graph.video_edges(session), "video")
    return {"video_id": video.id, "revision": video.revision}


def _replace_components(session: Session, video: Video, entries: list[ComponentInput]) -> bool:
    existing = {c.id: c for c in q.components_of(session, video.id)}
    for entry in entries:
        if entry.id is not None and entry.id not in existing:
            raise invalid_state(
                "A component occurrence does not belong to this video.", {"occurrence_id": entry.id}
            )
        if entry.component_video_id == video.id:
            raise ApiError(409, "cycle_detected", "A video cannot be its own component.", {})
        _require_video(session, entry.component_video_id, "components")

    kept_ids = {e.id for e in entries if e.id is not None}
    changed = False
    for occurrence_id, row in existing.items():
        if occurrence_id not in kept_ids:
            session.delete(row)
            changed = True
    session.flush()

    # Move retained rows to unused positions first to avoid transient uniqueness conflicts.
    retained = [existing[e.id] for e in entries if e.id is not None]
    needs_move = any(existing[e.id].position != e.position for e in entries if e.id is not None)
    if needs_move:
        top = session.scalar(
            select(func.max(VideoComponent.position)).where(VideoComponent.video_id == video.id)
        )
        base = (top or 0) + max((e.position for e in entries), default=0) + 1
        for offset, row in enumerate(retained):
            row.position = base + offset
        session.flush()

    for entry in entries:
        if entry.id is None:
            continue
        row = existing[entry.id]
        notes = row.notes if "notes" not in entry.model_fields_set else entry.notes
        if (row.component_video_id, row.notes) != (entry.component_video_id, notes):
            changed = True
        if needs_move and existing[entry.id].position != entry.position:
            changed = True
        row.component_video_id = entry.component_video_id
        row.position = entry.position
        row.notes = notes
    session.flush()
    for entry in entries:
        if entry.id is None:
            session.add(
                VideoComponent(
                    video_id=video.id,
                    component_video_id=entry.component_video_id,
                    position=entry.position,
                    notes=entry.notes,
                )
            )
            changed = True
    session.flush()
    return changed


def edit_video(session: Session, video_id: int, command: VideoEdit) -> JsonValue:
    video = q.get_video(session, video_id)
    q.check_revision(video, command.expected_revision)
    fields = command.model_fields_set
    changed = False

    classification = (
        command.clip_classification
        if "clip_classification" in fields and command.clip_classification is not None
        else video.clip_classification
    )
    source = command.source_video_id if "source_video_id" in fields else video.source_video_id
    _check_source(classification, source, video.id)
    if "source_video_id" in fields and source is not None:
        _require_video(session, source, "source_video_id")

    if "name" in fields and command.name is not None and command.name != video.name:
        video.name = command.name
        changed = True
    if "notes" in fields and command.notes != video.notes:
        video.notes = command.notes
        changed = True
    if (classification, source) != (video.clip_classification, video.source_video_id):
        video.clip_classification = classification
        video.source_video_id = source
        changed = True
    session.flush()
    if "components" in fields and command.components is not None:
        changed = _replace_components(session, video, command.components) or changed
    graph.ensure_acyclic(graph.video_edges(session), "video")
    if changed:
        bump(session, video)
    session.flush()
    return {"video_id": video.id, "revision": video.revision}


def video_dependencies(session: Session, video_id: int) -> list[dict[str, JsonValue]]:
    deps: list[dict[str, JsonValue]] = []
    for file_id in session.scalars(
        select(File.id).where(File.video_id == video_id).order_by(File.id)
    ):
        deps.append({"kind": "assigned_file", "id": file_id, "occurrence_id": None})
    for clip_id in session.scalars(
        select(Video.id).where(Video.source_video_id == video_id).order_by(Video.id)
    ):
        deps.append({"kind": "clip_source", "id": clip_id, "occurrence_id": None})
    for owner_id, occurrence_id in session.execute(
        select(VideoComponent.video_id, VideoComponent.id)
        .where(VideoComponent.component_video_id == video_id)
        .order_by(VideoComponent.video_id, VideoComponent.id)
    ):
        deps.append({"kind": "component", "id": owner_id, "occurrence_id": occurrence_id})
    return deps


def delete_blocked(dependencies: list[dict[str, JsonValue]]) -> ApiError:
    return ApiError(
        409,
        "delete_blocked",
        "Other records depend on this record; remove those references first.",
        {
            "dependencies": list(dependencies[:100]),
            "truncated": len(dependencies) > 100,
            "dependency_count": len(dependencies),
        },
    )


def delete_video(session: Session, video_id: int, command: DeleteCommand) -> JsonValue:
    video = session.get(Video, video_id)
    if video is None:
        raise not_found("video", video_id)
    q.check_revision(video, command.expected_revision)
    deps = video_dependencies(session, video_id)
    if deps:
        raise delete_blocked(deps)
    for row in q.components_of(session, video_id):
        session.delete(row)
    for assoc, _ in q.video_origins_of(session, video_id):
        session.delete(assoc)
    session.flush()
    session.delete(video)
    session.flush()
    return {"video_id": video_id, "deleted": True}
