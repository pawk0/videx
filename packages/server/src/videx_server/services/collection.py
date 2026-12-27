"""Per-file collection, collection review, and provisional completion (docs/API.md
section 6)."""

import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import cast

from pydantic import BaseModel, JsonValue
from sqlalchemy.orm import Session

from videx_contracts.api.commands import Acknowledgment
from videx_contracts.api.previews import (
    CollectionBatchFailed,
    CollectionBatchItem,
    CollectionBatchResult,
    CollectionBatchSaved,
    CollectionInput,
    CollectionPreviewRequest,
    CollectionResult,
    CollectionSave,
    Resolution,
)
from videx_contracts.errors import ErrorBody
from videx_contracts.wire import canonical_value
from videx_server.db.models import File, FileAddition
from videx_server.errors import ApiError, invalid_state
from videx_server.receipts import kinds
from videx_server.receipts.store import MutationOutcome
from videx_server.services import queries as q
from videx_server.services.context import Services, bump
from videx_server.services.plans import Plan, commit
from videx_server.services.review import (
    FileState,
    Resolver,
    apply_collection,
    blocked,
    blockers_json,
    fingerprint_mismatch,
    load_state,
    new_state,
    persist,
    prefetch_states,
    state_json,
)

log = logging.getLogger("videx.api")


def merge_required(survivor_id: int, provisional_id: int) -> ApiError:
    return ApiError(
        409,
        "merge_required",
        "Another record already has this fingerprint; review an explicit merge instead.",
        {"file_id": survivor_id, "provisional_file_id": provisional_id},
    )


def plan_collection(
    session: Session,
    collection: CollectionInput,
    complete_file_id: int | None,
    resolutions: list[Resolution],
    now: Callable[[], datetime],
) -> Plan:
    fp = collection.fingerprint
    exact = q.file_by_fingerprint(session, fp.hash_algorithm, fp.full_hash, fp.byte_size)
    state_deps: dict[str, JsonValue] = {"exact_match_id": None if exact is None else exact.id}
    target: File | None
    if complete_file_id is not None:
        target = q.get_file(session, complete_file_id)
        if not target.is_provisional:
            raise invalid_state(
                "Only a provisional record can be completed.", {"file_id": target.id}
            )
        base = load_state(session, target)
        state_deps["target"] = state_json(base)
        if fingerprint_mismatch(base, fp.full_hash, fp.byte_size):
            return Plan(
                action="collection",
                status="blocked",
                proposal={
                    "file_id": target.id,
                    "blockers": blockers_json(
                        [
                            blocked(
                                "fingerprint_mismatch",
                                "The record's known hash or size differs from the collected "
                                "fingerprint; fix the manual value first.",
                                {"file_id": target.id},
                            )
                        ]
                    ),
                },
                state=state_deps,
            )
        if exact is not None:
            raise merge_required(exact.id, target.id)
        base.hash_algorithm, base.full_hash, base.byte_size = (
            fp.hash_algorithm,
            fp.full_hash,
            fp.byte_size,
        )
    elif exact is not None:
        target = exact
        base = load_state(session, exact)
        state_deps["target"] = state_json(base)
    else:
        target = None
        base = new_state(collection)
        state_deps["target"] = None

    before = state_json(base)
    final = base.copy()
    resolver = Resolver(resolutions)
    apply_collection(final, collection, resolver)
    resolver.finish()
    proposal: dict[str, JsonValue] = {
        "file_id": None if target is None else target.id,
        "creates": target is None,
        "completes_provisional": complete_file_id is not None,
        "before": before,
        "after": state_json(final),
        "filename_added": collection.filename not in base.filenames,
        "blockers": [],
    }
    status = "needs_resolution" if resolver.unresolved else "ready"
    # A known file collected again unchanged (its stored state, as loaded, is the final one)
    # needs no writes. A completed provisional record always changes: it gains a fingerprint.
    unchanged = target is not None and complete_file_id is None and final == base

    def apply() -> CollectionResult:
        if unchanged:
            assert target is not None
            return CollectionResult(file_id=target.id, revision=target.revision, created=False)
        return _apply(session, target, final, now())

    return Plan(
        action="collection",
        status=status,
        proposal=proposal,
        state=state_deps,
        conflicts=resolver.conflicts,
        apply=apply if status == "ready" else None,
    )


def _apply(
    session: Session, target: File | None, final: FileState, now: datetime
) -> CollectionResult:
    created = target is None
    if target is None:
        target = File(
            hash_algorithm=final.hash_algorithm,
            full_hash=final.full_hash,
            byte_size=final.byte_size,
            assessment="unreviewed",
            revision=1,
        )
        session.add(target)
        session.flush()
        session.add(FileAddition(file_id=target.id, added_at=now))
    changed = persist(session, target, final, now)
    if changed and not created:
        bump(session, target)
    session.flush()
    return CollectionResult(file_id=target.id, revision=target.revision, created=created)


def save_unreviewed(
    session: Session, command: CollectionSave, now: Callable[[], datetime]
) -> BaseModel:
    """Collection without a token: all supplied changes, or none if review is needed."""
    plan = plan_collection(session, command.collection(), None, [], now)
    if plan.status != "ready" or plan.apply is None:
        raise ApiError(
            409,
            "collection_review_required",
            "Collected values differ from the catalog; review them before saving.",
            {
                "file_id": plan.proposal.get("file_id"),
                "conflicts": [c.model_dump(mode="json") for c in plan.conflicts],
            },
        )
    return plan.apply()


def preview_parameters(request: CollectionPreviewRequest) -> JsonValue:
    return {
        "collection": canonical_value(request.collection),
        "complete_file_id": request.complete_file_id,
    }


def check_token_matches(claims: dict[str, JsonValue], collection: CollectionInput) -> None:
    parameters = claims.get("parameters")
    if not isinstance(parameters, dict) or parameters.get("collection") != canonical_value(
        collection
    ):
        raise ApiError(
            400,
            "preview_action_mismatch",
            "The preview token was issued for a different collection.",
        )


def planner_from_claims(
    now: Callable[[], datetime],
) -> Callable[[Session, dict[str, JsonValue]], Plan]:
    def planner(session: Session, claims: dict[str, JsonValue]) -> Plan:
        parameters = claims["parameters"]
        assert isinstance(parameters, dict)
        collection = CollectionInput.model_validate(parameters["collection"])
        target = parameters["complete_file_id"]
        resolutions = [
            Resolution.model_validate(r) for r in cast(list[JsonValue], claims["resolutions"])
        ]
        return plan_collection(session, collection, cast(int | None, target), resolutions, now)

    return planner


def _saver(services: Services) -> Callable[[Session, CollectionSave], BaseModel]:
    """Apply one collection command inside the write transaction: directly, or as the reviewed
    preview its token names."""

    def apply(session: Session, command: CollectionSave) -> BaseModel:
        token = command.preview_token
        if token is None:
            return save_unreviewed(session, command, services.now)
        planner = planner_from_claims(services.now)

        def checked(session: Session, claims: dict[str, JsonValue]) -> Plan:
            check_token_matches(claims, command.collection())
            return planner(session, claims)

        return commit(services.signer, session, token, "collection", services.now(), checked)

    return apply


def save(services: Services, command: CollectionSave) -> MutationOutcome:
    """Save one collected file in its own transaction."""
    apply = _saver(services)
    return services.mutate(
        kinds.COLLECTION_SAVE, {}, command, lambda session: apply(session, command)
    )


def _failed(error: ApiError) -> CollectionBatchFailed:
    body = ErrorBody(
        code=error.code, message=error.message, details=error.details, retryable=error.retryable
    )
    return CollectionBatchFailed(status="error", http_status=error.status, error=body)


def _saved(outcome: MutationOutcome) -> CollectionBatchSaved:
    ack = Acknowledgment.model_validate(outcome.acknowledgment, strict=False)
    return CollectionBatchSaved(status="saved", acknowledgment=ack, replayed=outcome.replayed)


def prefetch(session: Session, commands: Sequence[CollectionSave]) -> None:
    """Load the known files the commands name, with their names and origins, in a few queries
    for the whole batch."""
    files = q.prefetch_files_by_fingerprint(
        session,
        (
            (c.fingerprint.hash_algorithm, c.fingerprint.full_hash, c.fingerprint.byte_size)
            for c in commands
        ),
    )
    prefetch_states(session, files)


def save_many(services: Services, commands: list[CollectionSave]) -> CollectionBatchResult:
    """Save the commands in one transaction, each under its own savepoint and receipt.

    A refused item (review required, merge required, a stale preview...) saves nothing and is
    reported in its place; the other items commit together. An unexpected failure rolls back
    the whole transaction; the items are then saved one transaction each (``save_each``), so
    the failure is reported for the items it affects and the others are still saved.
    """
    try:
        outcomes = services.mutate_many(
            kinds.COLLECTION_SAVE,
            commands,
            _saver(services),
            lambda session: prefetch(session, commands),
        )
    except ApiError:  # Busy before anything was saved: the whole request fails.
        raise
    except Exception:
        log.exception("a collection batch failed; saving its items one at a time")
        return save_each(services, commands)
    return CollectionBatchResult(
        items=[_failed(o) if isinstance(o, ApiError) else _saved(o) for o in outcomes]
    )


def save_each(services: Services, commands: list[CollectionSave]) -> CollectionBatchResult:
    """Save each command as ``save`` would, in its own transaction and under its own receipt.

    One item's failure never stops or undoes the others; it is reported in that item's place.
    """
    items: list[CollectionBatchItem] = []
    for command in commands:
        try:
            outcome = save(services, command)
        except ApiError as exc:
            items.append(_failed(exc))
            continue
        except Exception:  # Reported for this item; the earlier items stay saved.
            log.exception("unhandled error in a collection batch item")
            items.append(
                _failed(
                    ApiError(
                        500,
                        "internal_error",
                        "An internal error occurred; retry the same request.",
                        retryable=True,
                    )
                )
            )
            continue
        items.append(_saved(outcome))
    return CollectionBatchResult(items=items)
