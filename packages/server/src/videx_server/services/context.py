"""Dependencies shared by every service: database, configuration, signing, and clock."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from videx_server.config import Settings
from videx_server.db.engine import Database
from videx_server.db.models import File, Video
from videx_server.previews.tokens import TokenSigner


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


def bump(session: Session, owner: File | Video) -> None:
    """Increment an owner's revision at most once per transaction."""
    bumped: set[tuple[str, int]] = session.info.setdefault("videx_bumped", set())
    key = (type(owner).__name__, owner.id)
    if key not in bumped:
        bumped.add(key)
        owner.revision += 1
