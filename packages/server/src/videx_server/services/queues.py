"""Saved review queues: going through a list one by one (docs/DESIGN.md "Catalog views").

A queue keeps the items of a list, by number, in the order the list had when the queue was
started, so decisions made on the way cannot move an item to another place in it. Which items
are still waiting is not saved: that is read from the catalog each time.
"""

import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete
from sqlalchemy.orm import Session

from videx_server.db.models import ReviewQueue

# Starting a queue deletes the oldest beyond this many. Opening a file from the unidentified
# list starts one too, so there can be many in a day.
MAX_QUEUES = 200


@dataclass(frozen=True, slots=True)
class QueuePosition:
    """Where an item sits in a review queue.

    ``index`` is its 1-based place among all ``total`` items the queue was started with, done
    ones included, so neither changes on the way; ``None`` when the item is not in the queue.
    ``left`` counts the items still waiting, and ``waiting`` says whether this is one of them.
    """

    index: int | None
    total: int
    left: int
    waiting: bool
    previous_id: int | None
    next_id: int | None


def position(item_ids: Sequence[int], waiting: Collection[int], item_id: int) -> QueuePosition:
    """The nearest items around ``item_id`` in the queue that are still ``waiting``.

    An item keeps its place once it is done, so "next" still means the one that followed it.
    For an item that is not in the queue, next is the first one waiting.
    """
    # Where the item is; one that is not in the queue comes before all of it.
    at = item_ids.index(item_id) if item_id in item_ids else -1
    before = [i for i in item_ids[: max(at, 0)] if i in waiting]
    after = [i for i in item_ids[at + 1 :] if i in waiting]
    here = at >= 0 and item_id in waiting
    return QueuePosition(
        index=at + 1 if at >= 0 else None,
        total=len(item_ids),
        left=len(before) + here + len(after),
        waiting=here,
        previous_id=before[-1] if before else None,
        next_id=after[0] if after else None,
    )


def save(
    session: Session, kind: str, list_query: str, item_ids: Sequence[int], now: datetime
) -> int:
    """Save a queue and return its number; the oldest queues make room for it."""
    queue = ReviewQueue(
        kind=kind,
        list_query=list_query,
        item_ids_json=json.dumps(item_ids, separators=(",", ":")),
        created_at=now,
    )
    session.add(queue)
    session.flush()
    session.execute(delete(ReviewQueue).where(ReviewQueue.id <= queue.id - MAX_QUEUES))
    return queue.id


def item_ids_of(queue: ReviewQueue) -> list[int]:
    ids: list[int] = json.loads(queue.item_ids_json)
    return ids
