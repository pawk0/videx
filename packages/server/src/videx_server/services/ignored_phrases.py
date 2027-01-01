"""The phrases left out of possible matches and new video names (docs/DESIGN.md "Ignored phrases"):
the list, and the browser commands that change it."""

import re
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from videx_contracts.api import commands as c
from videx_contracts.common import Contract, Id, Text
from videx_server.db.models import IgnoredPhrase
from videx_server.errors import ApiError, conflict, not_found
from videx_server.naming.ignored import ignored_pattern, phrase_pattern


class IgnoredPhraseAdd(c.Mutation):
    phrase: Text


class IgnoredPhraseRemove(c.Mutation):
    pass


class IgnoredPhraseResult(Contract):
    phrase_id: Id


def listed(session: Session) -> Sequence[IgnoredPhrase]:
    """Every ignored phrase, in alphabetical order."""
    order = (func.lower(IgnoredPhrase.phrase), IgnoredPhrase.id)
    return session.scalars(select(IgnoredPhrase).order_by(*order)).all()


def pattern(session: Session) -> re.Pattern[str] | None:
    """What matches the ignored phrases in a folded name; None when there are none."""
    return ignored_pattern(session.scalars(select(IgnoredPhrase.phrase)))


def add(session: Session, command: IgnoredPhraseAdd, now: datetime) -> IgnoredPhraseResult:
    phrase = command.phrase.strip()
    try:
        wanted = phrase_pattern(phrase).casefold()
    except ValueError as exc:
        raise ApiError(422, "validation_error", str(exc)) from exc
    for other in listed(session):
        if phrase_pattern(other.phrase).casefold() == wanted:
            raise conflict(
                "ignored_phrase_exists",
                f"This phrase is already ignored, as “{other.phrase}”.",
                {"phrase_id": other.id},
            )
    record = IgnoredPhrase(phrase=phrase, added_at=now)
    session.add(record)
    session.flush()
    return IgnoredPhraseResult(phrase_id=record.id)


def remove(session: Session, phrase_id: int) -> IgnoredPhraseResult:
    record = session.get(IgnoredPhrase, phrase_id)
    if record is None:
        raise not_found("ignored phrase", phrase_id)
    session.delete(record)
    session.flush()
    return IgnoredPhraseResult(phrase_id=phrase_id)
