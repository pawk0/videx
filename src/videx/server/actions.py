"""Changes that touch several records and are previewed first (docs/DESIGN.md "Assessment").

A plan is computed from the catalog as it is, shown as plain lines, and applied only when the
same plan, recomputed inside the confirming transaction, still has the digest the person saw.
A change to anything the plan depends on changes its lines, so a stale preview is refused.
"""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from videx.server.catalog import (
    ACCEPTED,
    child_ids,
    components_of,
    get_file,
    parent_ids,
    reaches,
    video_edges,
)
from videx.server.db import Component, File, Video
from videx.wire import Assessment


@dataclass(frozen=True, slots=True)
class Ready:
    changes: list[str]
    apply: Callable[[], None]

    @property
    def digest(self) -> str:
        return hashlib.sha256("\n".join(self.changes).encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class Blocked:
    reasons: list[str]


type Plan = Ready | Blocked


def _statuses(final: dict[File, tuple[Assessment, str]]) -> Ready:
    """A plan setting each file's assessment; ``final`` maps it to (status, reason)."""
    moves = {f: s for f, s in final.items() if f.assessment != s[0]}
    changes = [
        f"#{f.id}: {f.assessment} → {status} ({reason})"
        for f, (status, reason) in sorted(moves.items(), key=lambda item: item[0].id)
    ]

    def apply() -> None:
        for file, (status, _) in moves.items():
            file.assessment = status

    return Ready(changes, apply)


def plan_replace(session: Session, old: File, replacement: File) -> Plan:
    """Keep ``replacement`` and reject ``old``. When ``old`` is a re-encode, its source is
    rejected too if it is superseded and no other accepted re-encode of it remains."""
    if old.id == replacement.id or old.video_id is None or old.video_id != replacement.video_id:
        return Blocked(["Replace with needs another file of the same video."])
    final: dict[File, tuple[Assessment, str]] = {
        old: ("rejected", "replaced"),
        replacement: ("kept", "replacement"),
    }
    parents = parent_ids(session, old.id)
    if old.derivation_type == "reencode" and len(parents) == 1 and parents[0] != replacement.id:
        source = get_file(session, parents[0])
        siblings = [get_file(session, c) for c in child_ids(session, source.id)]
        accepted = [
            s.id
            for s in siblings
            if s.derivation_type == "reencode" and final.get(s, (s.assessment, ""))[0] in ACCEPTED
        ]
        if source.assessment == "superseded" and not accepted:
            final[source] = ("rejected", "superseded source with no accepted encode left")
    return _statuses(final)


def plan_keep_encode(session: Session, encode: File) -> Plan:
    parents = parent_ids(session, encode.id)
    if encode.derivation_type != "reencode" or len(parents) != 1:
        return Blocked(["Keep encode needs a re-encode with one known parent."])
    source = get_file(session, parents[0])
    return _statuses({encode: ("kept", "accepted encode"), source: ("superseded", "its source")})


def plan_keep_one(
    session: Session, video: Video, keep: File, reject: list[int], assessment: Assessment
) -> Plan:
    """Give ``keep`` the assessment (assigning it to ``video``) and reject the ``reject`` files,
    which must still be unreviewed files of that video, as the page showing them said."""
    others = [get_file(session, i) for i in reject if i != keep.id]
    if any(f.video_id != video.id or f.assessment != "unreviewed" for f in others):
        return Blocked(["Those files changed since the page was shown; look again."])
    final: dict[File, tuple[Assessment, str]] = dict.fromkeys(others, ("rejected", "not kept"))
    plan = _statuses({**final, keep: (assessment, "decided")})
    moving = keep.video_id != video.id

    def apply() -> None:
        keep.video_id = video.id
        plan.apply()

    changes = [f"#{keep.id} is assigned to v{video.id}"] if moving else []
    return Ready(changes + plan.changes, apply)


def _clash[T](a: T, b: T, empty: T) -> bool:
    return empty not in (a, b) and a != b


def _conflicts(session: Session, duplicate: Video, survivor: Video) -> list[str]:
    d, s = duplicate, survivor
    clashes = {
        "notes": _clash(d.notes, s.notes, None),
        "clip classifications": _clash(d.clip_classification, s.clip_classification, "unknown"),
        "source videos": _clash(d.source_video_id, s.source_video_id, None),
        "component lists": _clash(_entries(session, d.id), _entries(session, s.id), []),
    }
    return [f"The two have different {k}; make them agree first." for k, v in clashes.items() if v]


def _entries(session: Session, video_id: int) -> list[tuple[int, str | None]]:
    return [(c.component_video_id, c.notes) for c in components_of(session, video_id)]


def plan_merge_videos(session: Session, duplicate: Video, survivor: Video) -> Plan:
    """Move everything that uses ``duplicate`` to ``survivor``, fill its empty values, and delete
    ``duplicate``. Conflicting values block the merge rather than being discarded."""
    d, s = duplicate.id, survivor.id
    if d == s:
        return Blocked(["Choose another video to merge into."])
    if reasons := _conflicts(session, duplicate, survivor):
        return Blocked(reasons)
    graph = video_edges(session)
    merged = {k: {s if t == d else t for t in v} for k, v in graph.items() if k != d}
    merged[s] = merged.get(s, set()) | {s if t == d else t for t in graph.get(d, set())}
    if reaches(merged, merged[s], s):
        return Blocked(["One is part or source of the other; remove that link first."])
    files = session.scalars(select(File.id).where(File.video_id == d))
    clips = session.scalars(select(Video.id).where(Video.source_video_id == d))
    users = session.scalars(select(Component.video_id).where(Component.component_video_id == d))
    changes = [
        *(f"File #{i} moves to v{s}" for i in files),
        *(f"Clip v{i} gets source v{s}" for i in clips),
        *(f"v{i} lists v{s} instead of v{d}" for i in sorted(set(users))),
        *(f"v{s} takes the {label} of v{d}" for label in _fills(session, duplicate, survivor)),
        f"v{d} is deleted; its number is never used again",
    ]
    return Ready(changes, lambda: _merge(session, duplicate, survivor))


def _fills(session: Session, duplicate: Video, survivor: Video) -> list[str]:
    d, s = duplicate, survivor
    empty = {
        "notes": s.notes is None and d.notes is not None,
        "clip classification": s.clip_classification == "unknown" != d.clip_classification,
        "source": s.source_video_id is None and d.source_video_id is not None,
        "components": not _entries(session, s.id) and bool(_entries(session, d.id)),
    }
    return [label for label, fill in empty.items() if fill]


def _merge(session: Session, duplicate: Video, survivor: Video) -> None:
    d, s = duplicate.id, survivor.id
    survivor.notes = survivor.notes or duplicate.notes
    if survivor.clip_classification == "unknown":
        survivor.clip_classification = duplicate.clip_classification
    survivor.source_video_id = survivor.source_video_id or duplicate.source_video_id
    if not components_of(session, s):
        session.execute(update(Component).where(Component.video_id == d).values(video_id=s))
    session.execute(update(File).where(File.video_id == d).values(video_id=s))
    session.execute(update(Video).where(Video.source_video_id == d).values(source_video_id=s))
    session.execute(
        update(Component).where(Component.component_video_id == d).values(component_video_id=s)
    )
    session.delete(duplicate)  # Its own remaining component entries go with it.
