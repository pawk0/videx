"""Dependencies shared by every service: database, configuration, signing, and clock."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pydantic import BaseModel
from sqlalchemy.orm import Session

from videx_contracts.api.commands import Mutation
from videx_server.config import Settings
from videx_server.db.engine import Database
from videx_server.db.models import File, OperationReceipt, Video
from videx_server.errors import ApiError
from videx_server.previews.tokens import TokenSigner
from videx_server.receipts.store import (
    MutationOutcome,
    apply_mutation,
    command_digest,
    receipts_for,
    run_mutation,
)
from videx_server.services.matching import IndexCache

_BUMPED = "videx_bumped"


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Services:
    settings: Settings
    database: Database
    signer: TokenSigner
    clock: Callable[[], datetime] = field(default=utc_now)
    match_indexes: IndexCache = field(default_factory=IndexCache)

    def now(self) -> datetime:
        return self.clock().astimezone(UTC)

    def mutate(
        self,
        kind: str,
        target: dict[str, int],
        command: Mutation,
        apply: Callable[[Session], BaseModel],
    ) -> MutationOutcome:
        """Apply ``command`` once under its operation ID (docs/API.md section 3).

        ``kind`` and ``target`` (the record IDs from the URL) join the command body in the
        request digest, so reusing an operation ID for anything else is refused.
        """
        return run_mutation(
            self.database,
            operation_id=command.operation_id,
            kind=kind,
            digest=command_digest(kind, target, command),
            apply=apply,
        )

    def mutate_many[C: Mutation](
        self,
        kind: str,
        commands: Sequence[C],
        apply: Callable[[Session, C], BaseModel],
        prefetch: Callable[[Session], None] | None = None,
    ) -> list[MutationOutcome | ApiError]:
        """Apply each command once under its own operation ID, all in one write transaction.

        For commands whose route names no record (an empty ``target``). The commands' receipts
        are read in one query; ``prefetch``, if given, then loads whatever ``apply`` will need,
        once for all commands. Each command runs in its own savepoint: one refused with
        ``ApiError`` is rolled back alone and its error is returned in its place, and the
        others commit together. Any other exception rolls back the whole transaction and
        propagates, so nothing of the batch was saved.
        """
        outcomes: list[MutationOutcome | ApiError] = []
        with self.database.write() as session:
            receipts = receipts_for(session, (c.operation_id for c in commands))
            if prefetch is not None:
                prefetch(session)
            looked_up: set[str] = set()
            for command in commands:
                operation_id = command.operation_id
                # A repeated ID was looked up before an earlier command could add its receipt.
                receipt = (
                    session.get(OperationReceipt, operation_id)
                    if operation_id in looked_up
                    else receipts.get(operation_id)
                )
                looked_up.add(operation_id)
                try:
                    with session.begin_nested():
                        outcome = _mutate_in(session, receipt, kind, command, apply)
                except ApiError as exc:
                    outcomes.append(exc)
                else:
                    outcomes.append(outcome)
        return outcomes


def _mutate_in[C: Mutation](
    session: Session,
    receipt: OperationReceipt | None,
    kind: str,
    command: C,
    apply: Callable[[Session, C], BaseModel],
) -> MutationOutcome:
    session.info.pop(_BUMPED, None)  # Revisions count per command, not per transaction.
    return apply_mutation(
        session,
        receipt,
        operation_id=command.operation_id,
        kind=kind,
        digest=command_digest(kind, {}, command),
        apply=lambda s: apply(s, command),
    )


def bump(session: Session, owner: File | Video) -> None:
    """Increment an owner's revision at most once per command (``Services.mutate_many`` runs
    several commands in one transaction, each with its own increments)."""
    bumped: set[tuple[str, int]] = session.info.setdefault(_BUMPED, set())
    key = (type(owner).__name__, owner.id)
    if key not in bumped:
        bumped.add(key)
        owner.revision += 1
