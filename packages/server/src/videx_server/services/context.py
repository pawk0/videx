"""Dependencies shared by every service: database, configuration, signing, and clock."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pydantic import BaseModel
from sqlalchemy.orm import Session

from videx_contracts.api.commands import Mutation
from videx_server.config import Settings
from videx_server.db.engine import Database
from videx_server.db.models import File, Video
from videx_server.previews.tokens import TokenSigner
from videx_server.receipts.store import MutationOutcome, command_digest, run_mutation


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Services:
    settings: Settings
    database: Database
    signer: TokenSigner
    clock: Callable[[], datetime] = field(default=utc_now)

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


def bump(session: Session, owner: File | Video) -> None:
    """Increment an owner's revision at most once per transaction."""
    bumped: set[tuple[str, int]] = session.info.setdefault("videx_bumped", set())
    key = (type(owner).__name__, owner.id)
    if key not in bumped:
        bumped.add(key)
        owner.revision += 1
