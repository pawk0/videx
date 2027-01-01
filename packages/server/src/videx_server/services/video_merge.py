"""Merge a duplicate video into a surviving video (docs/DESIGN.md "Merging duplicate videos").

The preview moves every assigned file, clip-source link, and component reference from the
duplicate to the survivor, fills the survivor's empty fields from the duplicate, and blocks
on self-links, conflicting values, and cycles instead of discarding anything silently.
"""

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.orm import Session

from videx_contracts.api.previews import (
    Blocker,
    MergeVideoParams,
    RelatedFileRevision,
    RelatedVideoRevision,
    VideoMergeResult,
)
from videx_contracts.common import ApiWarning
from videx_server.db.models import File, Video, VideoComponent
from videx_server.errors import invalid_state
from videx_server.services import graph
from videx_server.services import queries as q
from videx_server.services.context import bump
from videx_server.services.plans import Plan
from videx_server.services.review import blocked, blockers_json


def _components(rows: list[VideoComponent]) -> list[JsonValue]:
    return [
        {
            "id": r.id,
            "component_video_id": r.component_video_id,
            "position": r.position,
            "notes": r.notes,
        }
        for r in rows
    ]


def _comparable(rows: list[VideoComponent]) -> list[tuple[int, int, str | None]]:
    return [(r.component_video_id, r.position, (r.notes or "").strip() or None) for r in rows]


def _video_state(video: Video, components: list[VideoComponent]) -> dict[str, JsonValue]:
    return {
        "id": video.id,
        "revision": video.revision,
        "name": video.name,
        "notes": video.notes,
        "clip_classification": video.clip_classification,
        "source_video_id": video.source_video_id,
        "not_wanted": video.not_wanted,
        "components": _components(components),
    }


def _blank(value: str | None) -> bool:
    return value is None or not value.strip()


def _self_link_blockers(
    survivor: Video,
    duplicate: Video,
    s_components: list[VideoComponent],
    d_components: list[VideoComponent],
) -> list[Blocker]:
    """Links between the two videos, which would become self-links."""
    did, sid = duplicate.id, survivor.id
    blockers: list[Blocker] = []
    if survivor.source_video_id == did:
        blockers.append(
            blocked(
                "self_link",
                f"v{sid} is a clip of v{did}; clear its source before merging.",
                {"video_id": sid, "field": "source_video_id"},
            )
        )
    if duplicate.source_video_id == sid:
        blockers.append(
            blocked(
                "self_link",
                f"v{did} is a clip of v{sid}; clear its source before merging.",
                {"video_id": did, "field": "source_video_id"},
            )
        )
    for owner, target, rows in ((sid, did, s_components), (did, sid, d_components)):
        if any(r.component_video_id == target for r in rows):
            blockers.append(
                blocked(
                    "self_link",
                    f"v{owner} lists v{target} as a component; remove it before merging.",
                    {"video_id": owner, "field": "components"},
                )
            )
    return blockers


def _conflict_blockers(
    survivor: Video,
    duplicate: Video,
    sources: tuple[int | None, int | None],
    s_components: list[VideoComponent],
    d_components: list[VideoComponent],
) -> list[Blocker]:
    """Values both videos set differently, which must be reconciled before merging.

    `sources` are the survivor's and duplicate's source videos, without links to each other.
    """
    blockers: list[Blocker] = []
    if {"clip", "not_clip"} <= {survivor.clip_classification, duplicate.clip_classification}:
        blockers.append(
            blocked(
                "classification_conflict",
                "One video is classified as a clip and the other as not a clip; "
                "edit one so they agree.",
                {
                    "survivor": survivor.clip_classification,
                    "duplicate": duplicate.clip_classification,
                },
            )
        )
    s_source, d_source = sources
    if s_source is not None and d_source is not None and s_source != d_source:
        blockers.append(
            blocked(
                "source_conflict",
                f"The videos have different source videos (v{s_source} and v{d_source}); "
                "edit one so they agree or clear the duplicate's.",
                {"survivor": s_source, "duplicate": d_source},
            )
        )
    if (
        not _blank(survivor.notes)
        and not _blank(duplicate.notes)
        and (survivor.notes or "").strip() != (duplicate.notes or "").strip()
    ):
        blockers.append(
            blocked(
                "notes_conflict",
                "Both videos have different notes; combine them on the survivor and "
                "clear or match the duplicate's.",
                {},
            )
        )
    if s_components and d_components and _comparable(s_components) != _comparable(d_components):
        blockers.append(
            blocked(
                "components_conflict",
                "Both videos have different component lists; make them identical or "
                "clear the duplicate's.",
                {},
            )
        )
    return blockers


def _cycle_blockers(session: Session, did: int, sid: int) -> list[Blocker]:
    """A cycle the video graph would contain once the duplicate's edges move to the survivor."""
    edges: dict[int, set[int]] = {}
    for node, targets in graph.video_edges(session).items():
        key = sid if node == did else node
        edges.setdefault(key, set()).update(sid if t == did else t for t in targets)
    cycle = graph.find_cycle(edges)
    if cycle is None:
        return []
    return [
        blocked(
            "cycle_detected",
            "The merged video graph would contain a cycle.",
            {"cycle": list(cycle)},
        )
    ]


def plan_merge_video(session: Session, params: MergeVideoParams) -> Plan:
    duplicate = q.get_video(session, params.duplicate_video_id)
    survivor = q.get_video(session, params.survivor_video_id)
    if duplicate.id == survivor.id:
        raise invalid_state("Select two different videos to merge.")
    did, sid = duplicate.id, survivor.id

    files = list(session.scalars(select(File).where(File.video_id == did).order_by(File.id)))
    clips = list(
        session.scalars(
            select(Video).where(Video.source_video_id == did, Video.id != sid).order_by(Video.id)
        )
    )
    incoming = list(
        session.scalars(
            select(VideoComponent)
            .where(VideoComponent.component_video_id == did, VideoComponent.video_id != sid)
            .order_by(VideoComponent.video_id, VideoComponent.id)
        )
    )
    owners = {o.video_id: q.get_video(session, o.video_id) for o in incoming}
    d_components = q.components_of(session, did)
    s_components = q.components_of(session, sid)

    d_source = None if duplicate.source_video_id == sid else duplicate.source_video_id
    s_source = None if survivor.source_video_id == did else survivor.source_video_id
    blockers = [
        *_self_link_blockers(survivor, duplicate, s_components, d_components),
        *_conflict_blockers(survivor, duplicate, (s_source, d_source), s_components, d_components),
    ]

    # Fill the survivor's empty values; conflicting values block above.
    classification = (
        survivor.clip_classification
        if survivor.clip_classification != "unknown"
        else duplicate.clip_classification
    )
    source = s_source if s_source is not None else d_source
    not_wanted = survivor.not_wanted or duplicate.not_wanted
    notes = survivor.notes if not _blank(survivor.notes) else duplicate.notes
    move_components = not s_components and bool(d_components)
    final_components = d_components if move_components else s_components

    if not blockers:
        blockers.extend(_cycle_blockers(session, did, sid))

    state: dict[str, JsonValue] = {
        "survivor": _video_state(survivor, s_components),
        "duplicate": _video_state(duplicate, d_components),
        "files": [{"id": f.id, "revision": f.revision} for f in files],
        "clips": [{"id": c.id, "revision": c.revision} for c in clips],
        "component_owners": [
            {"id": v.id, "revision": v.revision}
            for v in sorted(owners.values(), key=lambda v: v.id)
        ],
    }
    proposal: dict[str, JsonValue] = {
        "removed_video_id": did,
        "survivor_video_id": sid,
        "before": {
            "survivor": _video_state(survivor, s_components),
            "duplicate": _video_state(duplicate, d_components),
        },
        "result": {
            "name": survivor.name,
            "notes": notes,
            "clip_classification": classification,
            "source_video_id": source,
            "not_wanted": not_wanted,
            "components": [
                {
                    "component_video_id": r.component_video_id,
                    "position": r.position,
                    "notes": r.notes,
                }
                for r in final_components
            ],
        },
        "moved_file_ids": [f.id for f in files],
        "redirected_clip_ids": [c.id for c in clips],
        "redirected_components": [
            {"video_id": o.video_id, "occurrence_id": o.id, "position": o.position}
            for o in incoming
        ],
        "blockers": blockers_json(blockers),
    }
    warnings: list[ApiWarning] = []
    if files:
        warnings.append(
            ApiWarning(
                code="identity_tag_stale",
                message=f"Filenames tagged vx-v{did} become stale; a normal rename "
                f"updates them to v{sid}.",
            )
        )
    status = "blocked" if blockers else "ready"

    def apply() -> VideoMergeResult:
        for file in files:
            file.video_id = sid
            bump(session, file)
        for clip in clips:
            clip.source_video_id = sid
            bump(session, clip)
        for occurrence in incoming:
            occurrence.component_video_id = sid
            bump(session, owners[occurrence.video_id])
        session.flush()
        for row in d_components:
            if move_components:
                row.video_id = sid
            else:
                session.delete(row)
        session.flush()
        survivor.notes = notes
        survivor.clip_classification = classification
        survivor.source_video_id = source
        survivor.not_wanted = not_wanted
        bump(session, survivor)
        session.flush()
        session.delete(duplicate)
        session.flush()
        graph.ensure_acyclic(graph.video_edges(session), "video")
        related = sorted({*(c.id for c in clips), *owners}, key=int)
        return VideoMergeResult(
            removed_video_id=did,
            survivor_video_id=sid,
            revision=survivor.revision,
            changed_files=[RelatedFileRevision(file_id=f.id, revision=f.revision) for f in files],
            changed_related_videos=[
                RelatedVideoRevision(video_id=v, revision=q.get_video(session, v).revision)
                for v in related
            ],
        )

    return Plan(
        action="merge_video",
        status=status,
        proposal=proposal,
        state=state,
        warnings=warnings,
        apply=apply if status == "ready" else None,
    )
