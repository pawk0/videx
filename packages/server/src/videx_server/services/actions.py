"""Multi-record actions confirmed through signed previews (docs/API.md section 7)."""

from collections.abc import Callable
from datetime import datetime
from typing import NamedTuple, cast

from pydantic import JsonValue, TypeAdapter
from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from videx_contracts.api.previews import (
    ACTION_KINDS,
    ActionCommit,
    ActionPreviewRequest,
    Blocker,
    ChangedFile,
    CompleteFingerprintParams,
    CorrectFingerprintParams,
    FingerprintResult,
    KeepEncodeParams,
    MergeParams,
    MergeResult,
    PreviewEnvelope,
    RelatedFileRevision,
    ReplaceParams,
    Resolution,
    StatusChangeResult,
)
from videx_contracts.common import ACCEPTED_ASSESSMENTS, Assessment, Fingerprint
from videx_contracts.wire import canonical_value
from videx_server.db.models import File, FileParent, RenameEvent
from videx_server.errors import ApiError, invalid_state, validation_error
from videx_server.previews.tokens import peek_payload
from videx_server.receipts.store import MutationOutcome
from videx_server.services import graph
from videx_server.services import queries as q
from videx_server.services.collection import merge_required
from videx_server.services.context import Services, bump
from videx_server.services.files import fingerprint_exists
from videx_server.services.plans import Plan, commit, envelope
from videx_server.services.review import (
    Resolver,
    apply_collection,
    blocked,
    blockers_json,
    fingerprint_mismatch,
    json_list,
    load_state,
    merge_states,
    persist,
    require_video_exists,
    state_json,
)
from videx_server.services.video_merge import plan_merge_video

ACTION_REQUEST: TypeAdapter[ActionPreviewRequest] = TypeAdapter(ActionPreviewRequest)


def _file_state(file: File) -> dict[str, JsonValue]:
    return {
        "id": file.id,
        "revision": file.revision,
        "video_id": file.video_id,
        "assessment": file.assessment,
        "derivation_type": file.derivation_type,
    }


def _changes_result(session: Session, files: list[File]) -> StatusChangeResult:
    session.flush()
    return StatusChangeResult(
        changed_files=[
            ChangedFile(
                file_id=f.id, revision=f.revision, assessment=cast(Assessment, f.assessment)
            )
            for f in sorted(files, key=lambda f: f.id)
        ]
    )


def _set_statuses(session: Session, changes: list[tuple[File, str]]) -> list[File]:
    changed: list[File] = []
    for file, status in changes:
        if file.assessment != status:
            file.assessment = status
            bump(session, file)
            changed.append(file)
    return changed


# ---------------------------------------------------------------- replace


def plan_replace(session: Session, params: ReplaceParams) -> Plan:
    old = q.get_file(session, params.old_file_id)
    replacement = q.get_file(session, params.replacement_file_id)
    if old.id == replacement.id:
        raise invalid_state("Select a different file as the replacement.")
    if old.video_id is None or old.video_id != replacement.video_id:
        raise invalid_state(
            "Replace with requires two files assigned to the same video.",
            {"old_video_id": old.video_id, "replacement_video_id": replacement.video_id},
        )
    final: dict[int, str] = {old.id: "rejected", replacement.id: "kept"}
    files: dict[int, File] = {old.id: old, replacement.id: replacement}
    parents = q.parent_ids_of(session, old.id)
    state: dict[str, JsonValue] = {
        "old": _file_state(old),
        "replacement": _file_state(replacement),
        "old_parents": list(parents),
    }
    explanation: dict[str, JsonValue] = {"applies": False, "reason": "old file is not a re-encode"}
    if old.derivation_type == "reencode" and len(parents) == 1:
        parent = q.get_file(session, parents[0])
        files[parent.id] = parent
        children = [q.get_file(session, c) for c in q.child_ids_of(session, parent.id)]
        state["parent"] = _file_state(parent)
        state["parent_children"] = [_file_state(c) for c in children]
        if parent.id == replacement.id:
            explanation = {"applies": False, "reason": "the parent is the selected replacement"}
        else:
            parent_status = final.get(parent.id, parent.assessment)
            blocking = [
                c.id
                for c in children
                if c.derivation_type == "reencode"
                and final.get(c.id, c.assessment) in ACCEPTED_ASSESSMENTS
            ]
            if parent_status != "superseded":
                explanation = {"applies": False, "reason": "the parent is not superseded"}
            elif blocking:
                explanation = {
                    "applies": False,
                    "reason": "another accepted re-encode of the parent remains",
                    "blocking_file_ids": list(blocking),
                }
            else:
                final[parent.id] = "rejected"
                explanation = {
                    "applies": True,
                    "reason": "the superseded source has no accepted re-encode left",
                }
        explanation["parent_file_id"] = parent.id
    elif old.derivation_type == "reencode":
        explanation = {"applies": False, "reason": "the old file has no known direct parent"}

    changes = [
        {
            "file_id": fid,
            "before": files[fid].assessment,
            "after": status,
            "reason": "old file"
            if fid == old.id
            else "replacement"
            if fid == replacement.id
            else "superseded direct source",
        }
        for fid, status in sorted(final.items())
        if files[fid].assessment != status
    ]
    proposal: dict[str, JsonValue] = {
        "old_file_id": old.id,
        "replacement_file_id": replacement.id,
        "status_changes": cast(JsonValue, changes),
        "direct_parent_rule": explanation,
        "blockers": [],
    }

    def apply() -> StatusChangeResult:
        changed = _set_statuses(session, [(files[fid], s) for fid, s in sorted(final.items())])
        return _changes_result(session, changed)

    return Plan(
        action="replace",
        status="ready" if changes else "unchanged",
        proposal=proposal,
        state=state,
        apply=apply,
    )


# ---------------------------------------------------------------- keep encode


def plan_keep_encode(session: Session, params: KeepEncodeParams) -> Plan:
    child = q.get_file(session, params.file_id)
    parents = q.parent_ids_of(session, child.id)
    if child.derivation_type != "reencode" or len(parents) != 1:
        raise invalid_state(
            "Keep encode requires a re-encode with a known direct parent.", {"file_id": child.id}
        )
    parent = q.get_file(session, parents[0])
    plan_final = [(child, "kept"), (parent, "superseded")]
    changes = [
        {"file_id": f.id, "before": f.assessment, "after": s, "reason": r}
        for (f, s), r in zip(plan_final, ("accepted encode", "direct source"), strict=True)
        if f.assessment != s
    ]

    def apply() -> StatusChangeResult:
        return _changes_result(session, _set_statuses(session, plan_final))

    return Plan(
        action="keep_encode_supersede_source",
        status="ready" if changes else "unchanged",
        proposal={
            "file_id": child.id,
            "parent_file_id": parent.id,
            "status_changes": cast(JsonValue, changes),
            "blockers": [],
        },
        state={"child": _file_state(child), "parent": _file_state(parent)},
        apply=apply,
    )


# ---------------------------------------------------------------- fingerprints


def _fp(file: File) -> dict[str, JsonValue]:
    return {
        "hash_algorithm": file.hash_algorithm,
        "full_hash": file.full_hash,
        "byte_size": file.byte_size,
    }


def _set_fingerprint(session: Session, file: File, new: Fingerprint) -> FingerprintResult:
    file.hash_algorithm, file.full_hash, file.byte_size = (
        new.hash_algorithm,
        new.full_hash,
        new.byte_size,
    )
    bump(session, file)
    session.flush()
    return FingerprintResult(file_id=file.id, revision=file.revision)


def plan_correct(session: Session, params: CorrectFingerprintParams) -> Plan:
    file = q.get_file(session, params.file_id)
    if file.is_provisional:
        raise invalid_state(
            "Correction applies to complete fingerprints; complete this record instead.",
            {"file_id": file.id},
        )
    new = params.fingerprint
    other = q.file_by_fingerprint(session, new.hash_algorithm, new.full_hash, new.byte_size)
    if other is not None and other.id != file.id:
        raise fingerprint_exists(other.id)
    before = _fp(file)
    after = cast(dict[str, JsonValue], new.model_dump(mode="json"))

    def apply() -> FingerprintResult:
        return _set_fingerprint(session, file, new)

    return Plan(
        action="correct_fingerprint",
        status="unchanged" if before == after else "ready",
        proposal={
            "file_id": file.id,
            "revision": file.revision,
            "before": before,
            "after": after,
            "blockers": [],
        },
        state={
            "file": before,
            "revision": file.revision,
            "collision": None if other is None else other.id,
        },
        apply=apply,
    )


def plan_complete(session: Session, params: CompleteFingerprintParams) -> Plan:
    file = q.get_file(session, params.file_id)
    if not file.is_provisional:
        raise invalid_state("The record's fingerprint is already complete.", {"file_id": file.id})
    new = params.fingerprint
    before = _fp(file)
    after = cast(dict[str, JsonValue], new.model_dump(mode="json"))
    state: dict[str, JsonValue] = {"file": before, "revision": file.revision}
    blockers: list[Blocker] = []
    if (file.full_hash is not None and file.full_hash != new.full_hash) or (
        file.byte_size is not None and file.byte_size != new.byte_size
    ):
        blockers.append(
            blocked(
                "fingerprint_mismatch",
                "The record's known hash or size differs; fix the manual value first.",
                {"file_id": file.id},
            )
        )
    else:
        other = q.file_by_fingerprint(session, new.hash_algorithm, new.full_hash, new.byte_size)
        if other is not None:
            raise merge_required(other.id, file.id)

    def apply() -> FingerprintResult:
        return _set_fingerprint(session, file, new)

    return Plan(
        action="complete_fingerprint",
        status="blocked" if blockers else "ready",
        proposal={
            "file_id": file.id,
            "revision": file.revision,
            "before": before,
            "after": after,
            "blockers": blockers_json(blockers),
        },
        state=state,
        apply=None if blockers else apply,
    )


# ---------------------------------------------------------------- merge


class _ParentSet(NamedTuple):
    """One record's parents before the merge and as the merge proposes them."""

    child_id: int
    before: list[int]
    after: list[int]
    derivation_type: str | None
    revision: int


def _check_merge_pair(provisional: File, survivor: File, params: MergeParams) -> tuple[str, int]:
    """Reject records that cannot merge; returns the survivor's complete hash and size."""
    if provisional.id == survivor.id:
        raise invalid_state("Select two different records to merge.")
    if not provisional.is_provisional:
        raise invalid_state("Only a provisional record can be merged.", {"file_id": provisional.id})
    if survivor.is_provisional or survivor.full_hash is None or survivor.byte_size is None:
        raise invalid_state(
            "The surviving record needs a complete fingerprint.", {"file_id": survivor.id}
        )
    if params.collection is not None:
        cfp = params.collection.fingerprint
        if (cfp.full_hash, cfp.byte_size) != (survivor.full_hash, survivor.byte_size):
            raise invalid_state("The collected fingerprint must equal the survivor's.")
    return survivor.full_hash, survivor.byte_size


def _proposed_parent_sets(
    session: Session,
    provisional: File,
    survivor: File,
    children: list[File],
    derivation: str | None,
) -> list[_ParentSet]:
    """The survivor gains the provisional's parents; its children point at the survivor."""
    pid, sid = provisional.id, survivor.id
    s_before = q.parent_ids_of(session, sid)
    s_after = sorted({x if x != pid else sid for x in s_before + q.parent_ids_of(session, pid)})
    proposed = [_ParentSet(sid, s_before, s_after, derivation, survivor.revision)]
    for child in children:
        before = q.parent_ids_of(session, child.id)
        after = sorted({sid if x == pid else x for x in before})
        proposed.append(_ParentSet(child.id, before, after, child.derivation_type, child.revision))
    return proposed


def _chosen_parents(proposed: _ParentSet, key: str, resolver: Resolver, pid: int) -> list[int]:
    """The parent set after the reviewer's resolution: a subset, the current one, or as proposed."""
    resolution = resolver.claim(key)
    if resolution is None:
        return proposed.after
    if resolution.choice == "value":
        value = resolution.value
        if not isinstance(value, list) or not all(
            type(v) is int and v in proposed.after for v in value
        ):
            raise validation_error(key, "must be a subset of the proposed parent set")
        return sorted({cast(int, v) for v in value})
    if resolution.choice == "current":
        return [x for x in proposed.before if x != pid]
    return proposed.after


def _resolve_parent_sets(
    proposed: list[_ParentSet], resolver: Resolver, pid: int
) -> tuple[list[JsonValue], dict[int, list[int]], list[Blocker]]:
    """Each set's proposal entry, the final sets by child, and self-link and limit blockers."""
    blockers: list[Blocker] = []
    parent_sets: list[JsonValue] = []
    final_sets: dict[int, list[int]] = {}
    for index, entry in enumerate(proposed):
        key = f"/parent_sets/{index}/proposed_parent_file_ids"
        chosen = _chosen_parents(entry, key, resolver, pid)
        final_sets[entry.child_id] = chosen
        dropped = sorted(set(entry.after) - set(chosen))
        parent_sets.append(
            {
                "key": key,
                "child_file_id": entry.child_id,
                "derivation_type": entry.derivation_type,
                "revision": entry.revision,
                "before_parent_file_ids": list(entry.before),
                "proposed_parent_file_ids": list(chosen),
                "dropped_parent_file_ids": list(dropped),
            }
        )
        details: dict[str, JsonValue] = {"file_id": entry.child_id, "key": key}
        if entry.child_id in chosen:
            blockers.append(
                blocked("cycle_detected", "The merge would link the record to itself.", details)
            )
        problem = graph.parent_limit_problem(entry.derivation_type, len(chosen))
        if problem is not None:
            blockers.append(blocked("parent_limit_exceeded", problem, dict(details)))
    return parent_sets, final_sets, blockers


def _merged_cycle(
    session: Session, pid: int, sid: int, final_sets: dict[int, list[int]]
) -> Blocker | None:
    """A blocker if the file graph, with the provisional folded into the survivor, has a cycle."""
    edges = {
        k: {sid if x == pid else x for x in v}
        for k, v in graph.file_edges(session).items()
        if k != pid
    }
    for child_id, chosen in final_sets.items():
        edges[child_id] = set(chosen)
    cycle = graph.find_cycle(edges)
    if cycle is None:
        return None
    return blocked(
        "cycle_detected", "The merged graph would contain a cycle.", {"cycle": list(cycle)}
    )


def plan_merge(
    session: Session,
    params: MergeParams,
    resolutions: list[Resolution],
    now: Callable[[], datetime],
) -> Plan:
    provisional = q.get_file(session, params.provisional_file_id)
    survivor = q.get_file(session, params.survivor_file_id)
    full_hash, byte_size = _check_merge_pair(provisional, survivor, params)

    p_state = load_state(session, provisional)
    s_state = load_state(session, survivor)
    p_children = q.child_ids_of(session, provisional.id)
    affected_children = [q.get_file(session, c) for c in p_children if c != survivor.id]
    state: dict[str, JsonValue] = {
        "provisional": state_json(p_state),
        "survivor": state_json(s_state),
        "provisional_parents": json_list(q.parent_ids_of(session, provisional.id)),
        "survivor_parents": json_list(q.parent_ids_of(session, survivor.id)),
        "provisional_children": [
            {**_file_state(c), "parents": json_list(q.parent_ids_of(session, c.id))}
            for c in affected_children
        ],
        "rename_events": len(q.rename_events_of(session, provisional.id)),
    }
    base_proposal: dict[str, JsonValue] = {
        "removed_file_id": provisional.id,
        "survivor_file_id": survivor.id,
    }
    if fingerprint_mismatch(p_state, full_hash, byte_size):
        return Plan(
            action="merge_provisional",
            status="blocked",
            proposal={
                **base_proposal,
                "blockers": blockers_json(
                    [
                        blocked(
                            "fingerprint_mismatch",
                            "The provisional record's known hash or size differs from the "
                            "survivor's fingerprint; fix the manual value first.",
                            {"file_id": provisional.id},
                        )
                    ]
                ),
            },
            state=state,
        )

    resolver = Resolver(resolutions)
    final = merge_states(s_state, p_state, resolver)
    if params.collection is not None:
        apply_collection(final, params.collection, resolver, prefix="/collection")

    pid, sid = provisional.id, survivor.id
    proposed = _proposed_parent_sets(
        session, provisional, survivor, affected_children, final.derivation_type
    )
    parent_sets, final_sets, blockers = _resolve_parent_sets(proposed, resolver, pid)
    if not blockers:
        cycle = _merged_cycle(session, pid, sid, final_sets)
        if cycle is not None:
            blockers.append(cycle)
    resolver.finish()

    events = len(q.rename_events_of(session, pid))
    proposal: dict[str, JsonValue] = {
        **base_proposal,
        "fingerprint": {
            "hash_algorithm": "blake3",
            "full_hash": full_hash,
            "byte_size": byte_size,
        },
        "before": {"survivor": state_json(s_state), "provisional": state_json(p_state)},
        "result": state_json(final),
        "rename_events_redirected": events,
        "parent_sets": parent_sets,
        "blockers": blockers_json(blockers),
    }
    status = "blocked" if blockers else "needs_resolution" if resolver.unresolved else "ready"

    def apply() -> MergeResult:
        require_video_exists(session, final.video_id)
        session.execute(update(RenameEvent).where(RenameEvent.file_id == pid).values(file_id=sid))
        session.execute(delete(FileParent).where(FileParent.child_file_id == pid))
        session.execute(delete(FileParent).where(FileParent.parent_file_id == pid))
        session.flush()
        changed_related: list[RelatedFileRevision] = []
        for child_id, chosen in final_sets.items():
            current = set(q.parent_ids_of(session, child_id))
            session.execute(
                delete(FileParent).where(
                    FileParent.child_file_id == child_id,
                    FileParent.parent_file_id.in_(sorted(current - set(chosen))),
                )
            )
            for parent_id in sorted(set(chosen) - current):
                session.add(FileParent(child_file_id=child_id, parent_file_id=parent_id))
            session.flush()
            if child_id != sid:
                child = q.get_file(session, child_id)
                bump(session, child)
                changed_related.append(
                    RelatedFileRevision(file_id=child.id, revision=child.revision)
                )
        session.delete(provisional)
        session.flush()
        survivor_row = q.get_file(session, sid)
        persist(session, survivor_row, final, now())
        graph.ensure_parent_limit(
            sid, survivor_row.derivation_type, len(q.parent_ids_of(session, sid))
        )
        graph.ensure_acyclic(graph.file_edges(session), "file")
        bump(session, survivor_row)
        session.flush()
        return MergeResult(
            removed_file_id=pid,
            survivor_file_id=sid,
            revision=survivor_row.revision,
            changed_related_files=changed_related,
        )

    return Plan(
        action="merge_provisional",
        status=status,
        proposal=proposal,
        state=state,
        conflicts=resolver.conflicts,
        apply=apply if status == "ready" else None,
    )


# ---------------------------------------------------------------- dispatch


def plan_action(
    session: Session, request: ActionPreviewRequest, now: Callable[[], datetime]
) -> Plan:
    match request.action:
        case "replace":
            return plan_replace(session, request.parameters)
        case "keep_encode_supersede_source":
            return plan_keep_encode(session, request.parameters)
        case "correct_fingerprint":
            return plan_correct(session, request.parameters)
        case "complete_fingerprint":
            return plan_complete(session, request.parameters)
        case "merge_provisional":
            return plan_merge(session, request.parameters, request.resolutions, now)
        case "merge_video":
            return plan_merge_video(session, request.parameters)


def no_resolutions_expected(request: ActionPreviewRequest) -> None:
    if request.action != "merge_provisional" and request.resolutions:
        raise validation_error("resolutions", "this action takes no resolutions", "unexpected")


def preview_action(services: Services, request: ActionPreviewRequest) -> PreviewEnvelope:
    """Plan an action against the current catalog, signed for ``commit_action`` when ready."""
    no_resolutions_expected(request)
    now = services.now()
    with services.database.read() as session:
        plan = plan_action(session, request, services.now)
    return envelope(
        services.signer,
        plan,
        now,
        canonical_value(request.parameters),
        [canonical_value(r) for r in request.resolutions],
    )


def request_from_claims(claims: dict[str, JsonValue]) -> ActionPreviewRequest:
    return ACTION_REQUEST.validate_python(
        {
            "action": claims["action"],
            "parameters": claims["parameters"],
            "resolutions": claims["resolutions"],
        }
    )


def action_of(token: str) -> tuple[str, str]:
    """The action a preview token names and its receipt kind, read before verification.

    Only the receipt lookup uses these; ``commit`` verifies the token before anything changes.
    """
    try:
        action = peek_payload(token).get("action")
    except ApiError:
        action = None
    kind = ACTION_KINDS.get(action) if isinstance(action, str) else None
    if kind is None or not isinstance(action, str):
        raise ApiError(400, "invalid_preview_token", "The preview token is invalid.")
    return action, kind


def commit_action(services: Services, command: ActionCommit) -> tuple[str, MutationOutcome]:
    """Apply a reviewed action once: the plan is recomputed and must still match the preview."""
    action, kind = action_of(command.preview_token)

    def planner(session: Session, claims: dict[str, JsonValue]) -> Plan:
        return plan_action(session, request_from_claims(claims), services.now)

    outcome = services.mutate(
        kind,
        {},
        command,
        lambda session: commit(
            services.signer, session, command.preview_token, action, services.now(), planner
        ),
    )
    return action, outcome
