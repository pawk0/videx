"""Rename previews, pre-rename checks, and successful rename reports (docs/API.md
section 8)."""

import secrets
from datetime import datetime
from typing import cast

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.orm import Session

from videx_contracts.api.previews import (
    Blocker,
    PreviewEnvelope,
    RenamePreviewBatchFailed,
    RenamePreviewBatchItem,
    RenamePreviewBatchPreviewed,
    RenamePreviewBatchResult,
    RenamePreviewRequest,
    RenameReport,
    RenameReportResult,
    TagChange,
)
from videx_contracts.common import ApiWarning, format_timestamp
from videx_contracts.errors import ErrorBody
from videx_contracts.wire import canonical_value
from videx_server.db.models import File, RenameEvent, Video
from videx_server.errors import ApiError
from videx_server.naming.config import NamingConfig
from videx_server.naming.engine import NamingInput, propose
from videx_server.previews.tokens import TokenSigner
from videx_server.services import queries as q
from videx_server.services.context import bump
from videx_server.services.origins import add_filename
from videx_server.services.plans import (
    Plan,
    ensure_current,
    envelope,
    parse_timestamp,
    stale,
    verify_preview,
)
from videx_server.services.review import blocked, blockers_json

MIN_PREFIX = 8


def min_unique_prefix(session: Session, file_id: int, full_hash: str) -> int:
    """Shortest prefix (at least 8) distinguishing this hash from every other full hash."""
    others = session.scalars(
        select(File.full_hash).where(
            File.id != file_id,
            File.full_hash >= full_hash[:MIN_PREFIX],
            File.full_hash < full_hash[:MIN_PREFIX] + "g",
        )
    )
    length = MIN_PREFIX
    for other in others:
        if other is None:
            continue
        common = 0
        while common < 64 and other[common] == full_hash[common]:
            common += 1
        length = max(length, min(64, common + 1))
    return length


def restorable_filenames(session: Session, file_id: int) -> list[str]:
    names: set[str] = set()
    for event in q.rename_events_of(session, file_id):
        names.add(event.previous_filename)
        names.add(event.new_filename)
    return sorted(names)


def _blocked_plan(
    file_id: int, request: RenamePreviewRequest, blockers: list[Blocker], state: JsonValue
) -> Plan:
    return Plan(
        action="rename",
        status="blocked",
        proposal={
            "file_id": file_id,
            "mode": request.mode,
            "previous_filename": request.current_filename,
            "new_filename": None,
            "tag_changes": [],
            "blockers": blockers_json(blockers),
        },
        state=state,
    )


def plan_rename(session: Session, request: RenamePreviewRequest, naming: NamingConfig) -> Plan:
    file = q.get_file(session, request.file_id)
    fp = request.fingerprint
    identity_state: dict[str, JsonValue] = {
        "file_id": file.id,
        "fingerprint": [file.hash_algorithm, file.full_hash, file.byte_size],
    }
    if (file.hash_algorithm, file.full_hash, file.byte_size) != (
        fp.hash_algorithm,
        fp.full_hash,
        fp.byte_size,
    ):
        return _blocked_plan(
            file.id,
            request,
            [
                blocked(
                    "fingerprint_mismatch",
                    "The local file's fingerprint does not match this record.",
                )
            ],
            identity_state,
        )

    if request.mode == "restore":
        assert request.restore_filename is not None
        history = restorable_filenames(session, file.id)
        valid = request.restore_filename in history
        state: dict[str, JsonValue] = {**identity_state, "restore_target_valid": valid}
        if not valid:
            return _blocked_plan(
                file.id,
                request,
                [
                    blocked(
                        "historical_filename_missing",
                        "The selected name is not in this file's rename history.",
                    )
                ],
                state,
            )
        new = request.restore_filename
        return _rename_plan(file.id, request, new, [], [], state)

    video = session.get(Video, file.video_id) if file.video_id is not None else None
    min_prefix = min_unique_prefix(session, file.id, fp.full_hash)
    state = {
        **identity_state,
        "video_id": file.video_id,
        "clip_classification": None if video is None else video.clip_classification,
        "metadata": [file.width, file.height, file.scan_type, file.video_codec],
        "naming_config": naming.digest,
        "min_prefix_length": min_prefix,
    }
    # Any assessment is eligible: tagging unreviewed and rejected files too makes them easy to
    # find again, to move or delete after review.
    blockers: list[Blocker] = []
    if video is None:
        blockers.append(blocked("video_unassigned", "Assign the file to a video first."))
    if blockers or video is None:
        return _blocked_plan(file.id, request, blockers, state)

    result = propose(
        naming,
        NamingInput(
            filename=request.current_filename,
            video_id=video.id,
            full_hash=fp.full_hash,
            min_prefix_length=min_prefix,
            width=file.width,
            height=file.height,
            scan_type=file.scan_type,
            video_codec=file.video_codec,
            clip_classification=video.clip_classification,
        ),
    )
    warnings = [ApiWarning(code=w.code, message=w.message) for w in result.warnings]
    if result.blockers or result.new_filename is None:
        plan = _blocked_plan(
            file.id, request, [blocked(b.code, b.message) for b in result.blockers], state
        )
        plan.warnings = warnings
        return plan
    changes = [TagChange(kind=c.kind, before=c.before, after=c.after) for c in result.tag_changes]  # pyrefly: ignore[bad-argument-type]
    return _rename_plan(file.id, request, result.new_filename, changes, warnings, state)


def _rename_plan(
    file_id: int,
    request: RenamePreviewRequest,
    new: str,
    changes: list[TagChange],
    warnings: list[ApiWarning],
    state: JsonValue,
) -> Plan:
    unchanged = new == request.current_filename
    return Plan(
        action="rename",
        status="unchanged" if unchanged else "ready",
        proposal={
            "file_id": file_id,
            "mode": request.mode,
            "previous_filename": request.current_filename,
            "new_filename": new,
            "tag_changes": [] if unchanged else [c.model_dump(mode="json") for c in changes],
            "blockers": [],
        },
        state=state,
        warnings=warnings,
        claims={
            "rename": {
                "file_id": file_id,
                "fingerprint": cast(JsonValue, request.fingerprint.model_dump(mode="json")),
                "mode": request.mode,
                "previous_filename": request.current_filename,
                "new_filename": new,
            }
        },
    )


def rename_parameters(request: RenamePreviewRequest) -> JsonValue:
    return canonical_value(request)


def preview(
    session: Session,
    signer: TokenSigner,
    naming: NamingConfig,
    request: RenamePreviewRequest,
    now: datetime,
) -> PreviewEnvelope:
    """The signed preview envelope of ``POST /rename-previews``."""
    plan = plan_rename(session, request, naming)
    return envelope(signer, plan, now, rename_parameters(request), [])


def preview_many(
    session: Session,
    signer: TokenSigner,
    naming: NamingConfig,
    requests: list[RenamePreviewRequest],
    now: datetime,
) -> RenamePreviewBatchResult:
    """Preview each request as ``preview`` would, from one read of the catalog.

    The named files and their videos are loaded together first. An item refused with an error
    (an unknown file, for example) is reported in its place and does not stop the others."""
    # Held here because the session's identity map keeps loaded objects only weakly.
    loaded: list[File | Video] = list(
        session.scalars(select(File).where(File.id.in_({r.file_id for r in requests})))
    )
    video_ids = {f.video_id for f in loaded if isinstance(f, File) and f.video_id is not None}
    if video_ids:
        loaded.extend(session.scalars(select(Video).where(Video.id.in_(video_ids))))
    items: list[RenamePreviewBatchItem] = []
    for request in requests:
        try:
            previewed = preview(session, signer, naming, request, now)
        except ApiError as exc:
            body = ErrorBody(
                code=exc.code, message=exc.message, details=exc.details, retryable=exc.retryable
            )
            items.append(
                RenamePreviewBatchFailed(status="error", http_status=exc.status, error=body)
            )
        else:
            items.append(RenamePreviewBatchPreviewed(status="previewed", preview=previewed))
    return RenamePreviewBatchResult(items=items)


def check_rename(
    session: Session, signer: TokenSigner, naming: NamingConfig, token: str, now: datetime
) -> dict[str, JsonValue]:
    """Verify a reviewed rename against current state and issue an execution permit."""
    claims = verify_preview(signer, token, "rename", now)
    request = RenamePreviewRequest.model_validate(claims["parameters"])
    plan = plan_rename(session, request, naming)
    ensure_current(claims, plan)
    if claims.get("rename") != plan.claims.get("rename"):
        raise stale("rename", ["proposal"])
    expires_at = parse_timestamp(claims["expires_at"])
    permit = signer.sign(
        {
            "purpose": "rename_report",
            "nonce": secrets.token_hex(16),
            "preview_id": claims["preview_id"],
            "checked_at": format_timestamp(now),
            "expires_at": format_timestamp(expires_at),
            **cast(dict[str, JsonValue], claims["rename"]),
        }
    )
    return {
        "execution_permit": permit,
        "checked_at": format_timestamp(now),
        "expires_at": format_timestamp(expires_at),
    }


def record_report(
    session: Session, signer: TokenSigner, report: RenameReport
) -> RenameReportResult:
    """Record completed local work. Preview expiry and current eligibility are NOT checked."""
    claims = signer.verify(report.execution_permit, "rename_report")
    file_id = claims.get("file_id")
    previous = claims.get("previous_filename")
    new = claims.get("new_filename")
    if type(file_id) is not int or not isinstance(previous, str) or not isinstance(new, str):
        raise ApiError(400, "invalid_preview_token", "The execution permit is invalid.")
    file = session.get(File, file_id)
    if file is None:
        raise ApiError(
            409,
            "rename_report_target_missing",
            "The renamed file's catalog record no longer exists.",
            {"file_id": file_id},
        )
    if session.get(RenameEvent, report.event_id) is not None:
        raise ApiError(
            409,
            "operation_id_reused",
            "This event ID was already recorded for another report.",
            {"operation_id": report.operation_id},
        )
    add_filename(session, file.id, previous)
    add_filename(session, file.id, new)
    session.add(
        RenameEvent(
            event_id=report.event_id,
            file_id=file.id,
            previous_filename=previous,
            new_filename=new,
            completed_at=report.completed_at,
        )
    )
    bump(session, file)
    session.flush()
    return RenameReportResult(event_id=report.event_id, file_id=file.id, revision=file.revision)
