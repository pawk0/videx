"""Convert persistence rows into API contract models."""

import json
from typing import cast

from sqlalchemy.orm import Session

from videx_contracts.api import resources as r
from videx_contracts.common import (
    Assessment,
    ClipClassification,
    Component,
    DerivationType,
    OriginAssociation,
    OriginKind,
    PartialFingerprint,
    PrimaryVideo,
    RenameEvent,
    ScanType,
    TechnicalMetadata,
)
from videx_contracts.detections import ChecksRun, Detection, DetectionCode
from videx_server.db import models as m
from videx_server.services import queries as q


def fingerprint_of(file: m.File) -> PartialFingerprint:
    return PartialFingerprint.model_construct(
        hash_algorithm="blake3" if file.hash_algorithm is not None else None,
        full_hash=file.full_hash,
        byte_size=file.byte_size,
    )


def technical_of(file: m.File) -> TechnicalMetadata:
    return TechnicalMetadata.model_construct(
        duration_us=file.duration_us,
        container=file.container,
        primary_video=PrimaryVideo.model_construct(
            video_codec=file.video_codec,
            width=file.width,
            height=file.height,
            scan_type=cast(ScanType | None, file.scan_type),
        ),
        bitrate_bps=file.bitrate_bps,
        video_stream_bytes=file.video_stream_bytes,
    )


def checks_run(version: int | None, complete: bool | None) -> ChecksRun | None:
    """A group's stored run of checks, from its two columns; None while the group never ran."""
    if version is None or complete is None:
        return None
    return ChecksRun(version=version, complete=complete)


def detections_complete(probe: ChecksRun | None, read: ChecksRun | None) -> bool:
    """Whether both groups of checks ran, every check of them."""
    return all(run is not None and run.complete for run in (probe, read))


def detections_of(file: m.File) -> list[Detection]:
    """The file's stored detected issues, sorted by code, including dismissed ones."""
    detection_set = file.detection_set
    if detection_set is None:
        return []
    return [
        Detection.model_construct(
            code=cast(DetectionCode, item.code),
            details=json.loads(item.details),
            dismissed=item.dismissed,
        )
        for item in detection_set.items
    ]


def video_summary(video: m.Video) -> r.VideoSummary:
    return r.VideoSummary.model_construct(
        id=video.id,
        revision=video.revision,
        name=video.name,
        clip_classification=cast(ClipClassification, video.clip_classification),
        source_video_id=video.source_video_id,
        not_wanted=video.not_wanted,
    )


def video_detail(session: Session, video: m.Video) -> r.Video:
    return r.Video.model_construct(
        **dict(video_summary(video)),
        notes=video.notes,
        components=[
            Component.model_construct(
                id=c.id,
                component_video_id=c.component_video_id,
                position=c.position,
                notes=c.notes,
            )
            for c in q.components_of(session, video.id)
        ],
    )


def file_summary(file: m.File) -> r.FileSummary:
    stored = file.detection_set
    probe = None if stored is None else checks_run(stored.probe_version, stored.probe_complete)
    read = None if stored is None else checks_run(stored.read_version, stored.read_complete)
    return r.FileSummary.model_construct(
        id=file.id,
        revision=file.revision,
        video_id=file.video_id,
        fingerprint=fingerprint_of(file),
        is_provisional=file.is_provisional,
        assessment=cast(Assessment, file.assessment),
        derivation_type=cast(DerivationType | None, file.derivation_type),
        technical=technical_of(file),
        flaws=file.flaws,
        probe_checks=probe,
        read_checks=read,
        detections_complete=None if stored is None else detections_complete(probe, read),
        detections=detections_of(file),
    )


def file_detail(session: Session, file: m.File) -> r.File:
    names = q.origin_filenames_of(session, file.id)
    return r.File.model_construct(
        **dict(file_summary(file)),
        notes=file.notes,
        parent_file_ids=q.parent_ids_of(session, file.id),
        filenames=q.filenames_of(session, file.id),
        origins=[
            OriginAssociation.model_construct(
                origin_id=origin.id,
                kind=cast(OriginKind, origin.kind),
                value=origin.value,
                label=assoc.label,
                notes=assoc.notes,
                added_at=assoc.added_at,
                filenames=names.get(origin.id, []),
            )
            for assoc, origin in q.file_origins_of(session, file.id)
        ],
    )


def rename_event(event: m.RenameEvent) -> RenameEvent:
    return RenameEvent.model_construct(
        event_id=event.event_id,
        file_id=event.file_id,
        previous_filename=event.previous_filename,
        new_filename=event.new_filename,
        completed_at=event.completed_at,
    )
