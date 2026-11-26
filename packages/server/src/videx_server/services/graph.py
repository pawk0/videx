"""Relationship safeguards: acyclic file and video graphs, parent limits (docs/SCHEMA.md
section 6). Checks run against the proposed final graph inside the write transaction."""

from collections.abc import Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from videx_contracts.common import SINGLE_PARENT_DERIVATIONS
from videx_server.db.models import FileParent, Video, VideoComponent
from videx_server.errors import ApiError


def find_cycle(edges: Mapping[int, Iterable[int]]) -> list[int] | None:
    """Return one cycle (as a node path) in a directed graph, or ``None``."""
    white, grey, black = 0, 1, 2
    color: dict[int, int] = {}
    nodes = set(edges)
    for targets in edges.values():
        nodes.update(targets)
    for root in sorted(nodes):
        if color.get(root, white) != white:
            continue
        stack: list[tuple[int, list[int]]] = [(root, sorted(set(edges.get(root, ()))))]
        path = [root]
        color[root] = grey
        while stack:
            node, pending = stack[-1]
            if not pending:
                color[node] = black
                stack.pop()
                path.pop()
                continue
            nxt = pending.pop()
            state = color.get(nxt, white)
            if state == grey:
                return [*path[path.index(nxt) :], nxt]
            if state == white:
                color[nxt] = grey
                path.append(nxt)
                stack.append((nxt, sorted(set(edges.get(nxt, ())))))
    return None


def file_edges(session: Session) -> dict[int, set[int]]:
    """Child → parent edges for the whole catalog."""
    edges: dict[int, set[int]] = {}
    for child, parent in session.execute(
        select(FileParent.child_file_id, FileParent.parent_file_id)
    ):
        edges.setdefault(child, set()).add(parent)
    return edges


def ensure_file_not_own_ancestor(session: Session, file_id: int) -> None:
    """Fail when ``file_id`` is among its own ancestors after a change to its parent links.

    Any new cycle must pass through the edited file, so walking its ancestors one generation
    per query is enough; the rest of the catalog was acyclic before the change.
    """
    came_from: dict[int, int] = {}
    frontier = {file_id}
    while frontier:
        rows = session.execute(
            select(FileParent.child_file_id, FileParent.parent_file_id).where(
                FileParent.child_file_id.in_(sorted(frontier))
            )
        ).all()
        frontier = set()
        for child, parent in rows:
            if parent == file_id:
                path = [file_id, child]
                while path[-1] != file_id:
                    path.append(came_from[path[-1]])
                raise _cycle("file", [*reversed(path)])
            if parent not in came_from:
                came_from[parent] = child
                frontier.add(parent)


def video_edges(session: Session) -> dict[int, set[int]]:
    """Combined video graph: combined → component and clip → source."""
    edges: dict[int, set[int]] = {}
    for owner, component in session.execute(
        select(VideoComponent.video_id, VideoComponent.component_video_id)
    ):
        edges.setdefault(owner, set()).add(component)
    for clip, source in session.execute(
        select(Video.id, Video.source_video_id).where(Video.source_video_id.is_not(None))
    ):
        if source is not None:
            edges.setdefault(clip, set()).add(source)
    return edges


def ensure_acyclic(edges: Mapping[int, Iterable[int]], graph: str) -> None:
    cycle = find_cycle(edges)
    if cycle is not None:
        raise _cycle(graph, cycle)


def _cycle(graph: str, cycle: list[int]) -> ApiError:
    return ApiError(
        409,
        "cycle_detected",
        f"The change would create a cycle in the {graph} graph.",
        {"graph": graph, "cycle": list(cycle)},
    )


def parent_limit_problem(derivation_type: str | None, parent_count: int) -> str | None:
    if parent_count and derivation_type is None:
        return "Recording parent links requires a derivation type."
    if derivation_type in SINGLE_PARENT_DERIVATIONS and parent_count > 1:
        return f"Derivation type {derivation_type} allows at most one known parent."
    return None


def ensure_parent_limit(file_id: int, derivation_type: str | None, parent_count: int) -> None:
    problem = parent_limit_problem(derivation_type, parent_count)
    if problem is not None:
        raise ApiError(
            409,
            "parent_limit_exceeded",
            problem,
            {
                "file_id": file_id,
                "derivation_type": derivation_type,
                "parent_count": parent_count,
            },
        )
