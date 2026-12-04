"""Operation receipts and the retry-safe mutation sequence (docs/API.md section 3)."""

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from pydantic import BaseModel, JsonValue
from sqlalchemy import select
from sqlalchemy.orm import Session

from videx_contracts.wire import canonical_value
from videx_server.db.engine import Database
from videx_server.db.models import OperationReceipt
from videx_server.errors import ApiError
from videx_server.receipts.canonical import request_digest

RESULT_VERSION = 1


@dataclass(frozen=True, slots=True)
class MutationOutcome:
    acknowledgment: dict[str, JsonValue]
    replayed: bool

    def result[M: BaseModel](self, model: type[M]) -> M:
        """The acknowledged result as ``model``; a replay carries the stored JSON, not a model."""
        return model.model_validate(self.acknowledgment["result"])


def command_digest(kind: str, target: dict[str, int], command: BaseModel) -> str:
    body = canonical_value(command)
    body.pop("operation_id", None)
    return request_digest(kind, target, body)


def _acknowledgment(operation_id: str, kind: str, result: JsonValue) -> dict[str, JsonValue]:
    return {
        "result_version": RESULT_VERSION,
        "operation_id": operation_id,
        "operation_kind": kind,
        "result": result,
    }


def _replay(receipt: OperationReceipt, kind: str, digest: str) -> MutationOutcome:
    if receipt.operation_kind != kind or receipt.request_digest != digest:
        raise ApiError(
            409,
            "operation_id_reused",
            "This operation ID was already used for a different request.",
            {"operation_id": receipt.operation_id},
        )
    result: JsonValue = json.loads(receipt.result_json)
    return MutationOutcome(_acknowledgment(receipt.operation_id, kind, result), replayed=True)


def find_replay(
    session: Session, operation_id: str, kind: str, digest: str
) -> MutationOutcome | None:
    receipt = session.get(OperationReceipt, operation_id)
    return None if receipt is None else _replay(receipt, kind, digest)


def receipts_for(session: Session, operation_ids: Iterable[str]) -> dict[str, OperationReceipt]:
    """The stored receipts among ``operation_ids``, in one query."""
    ids = sorted(set(operation_ids))
    if not ids:
        return {}
    rows = session.scalars(select(OperationReceipt).where(OperationReceipt.operation_id.in_(ids)))
    return {r.operation_id: r for r in rows}


def apply_mutation(
    session: Session,
    receipt: OperationReceipt | None,
    *,
    operation_id: str,
    kind: str,
    digest: str,
    apply: Callable[[Session], BaseModel],
) -> MutationOutcome:
    """Inside an open write transaction: replay ``receipt``, the one stored for
    ``operation_id`` as read in this transaction, or apply the command and add its receipt.
    Several commands can share one transaction (``Services.mutate_many``)."""
    if receipt is not None:
        return _replay(receipt, kind, digest)
    result: JsonValue = apply(session).model_dump(mode="json")
    session.add(
        OperationReceipt(
            operation_id=operation_id,
            operation_kind=kind,
            request_digest=digest,
            result_json=json.dumps(result, separators=(",", ":"), sort_keys=True),
        )
    )
    session.flush()
    return MutationOutcome(_acknowledgment(operation_id, kind, result), replayed=False)


def run_mutation(
    database: Database,
    *,
    operation_id: str,
    kind: str,
    digest: str,
    apply: Callable[[Session], BaseModel],
    before_write: Callable[[], None] | None = None,
) -> MutationOutcome:
    """Receipt lookup, then one ``BEGIN IMMEDIATE`` transaction applying the command and
    saving its receipt. ``before_write`` runs after the receipt check (token verification)."""
    with database.read() as session:
        replay = find_replay(session, operation_id, kind, digest)
    if replay is not None:
        return replay
    if before_write is not None:
        before_write()
    with database.write() as session:
        return apply_mutation(
            session,
            session.get(OperationReceipt, operation_id),
            operation_id=operation_id,
            kind=kind,
            digest=digest,
            apply=apply,
        )
