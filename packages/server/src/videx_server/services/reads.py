"""Read endpoints: paginated listings, identity hints, identification (docs/API.md
section 4)."""

import base64
import difflib
import re
from dataclasses import dataclass

from pydantic import JsonValue
from sqlalchemy import Select, exists, or_, select
from sqlalchemy.orm import Session

from videx_contracts.api import resources as r
from videx_contracts.common import ApiWarning
from videx_contracts.tags import parse_identity_tag
from videx_server.db.models import (
    File,
    FileFilename,
    FileOrigin,
    FileParent,
    RenameEvent,
    Video,
    VideoComponent,
)
from videx_server.errors import ApiError
from videx_server.naming.engine import split_extension
from videx_server.receipts.canonical import canonical_json, parse_strict_json, sha256_hex
from videx_server.services import queries as q
from videx_server.services import serialize as s
from videx_server.services.renames import restorable_filenames

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


def invalid_cursor() -> ApiError:
    return ApiError(422, "invalid_cursor", "The cursor is invalid for this listing.")


@dataclass(frozen=True, slots=True)
class PageRequest:
    ordering: str
    filters: JsonValue
    limit: int = DEFAULT_LIMIT
    cursor: str | None = None

    def last_key(self) -> JsonValue:
        if self.cursor is None:
            return None
        try:
            padded = self.cursor + "=" * (-len(self.cursor) % 4)
            data = parse_strict_json(base64.urlsafe_b64decode(padded.encode("ascii")))
        except ValueError as exc:
            raise invalid_cursor() from exc
        if (
            not isinstance(data, dict)
            or data.get("o") != self.ordering
            or data.get("f") != sha256_hex(self.filters)
        ):
            raise invalid_cursor()
        return data.get("k")

    def next_cursor(self, key: JsonValue) -> str:
        raw = canonical_json({"o": self.ordering, "f": sha256_hex(self.filters), "k": key})
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def check_limit(limit: int) -> int:
    if not 1 <= limit <= MAX_LIMIT:
        raise ApiError(
            422,
            "validation_error",
            "The request is invalid.",
            {"fields": [{"field": "limit", "code": "out_of_range", "message": "1-200"}]},
        )
    return limit


def _id_after(page: PageRequest) -> int:
    key = page.last_key()
    if key is None:
        return 0
    if type(key) is not int:
        raise invalid_cursor()
    return key


def _page_by_id[T: (Video, File)](
    session: Session, stmt: Select[T], page: PageRequest
) -> tuple[list[T], str | None]:
    rows = list(session.scalars(stmt.limit(page.limit + 1)))
    has_more = len(rows) > page.limit
    rows = rows[: page.limit]
    next_cursor = page.next_cursor(rows[-1].id) if has_more and rows else None
    return rows, next_cursor


def filter_videos[*Ts](
    stmt: Select[*Ts],
    text: str | None,
    clip_classification: str | None,
    source_missing: bool | None,
) -> Select[*Ts]:
    """Apply the video listing filters shared by the API and the browser catalog."""
    if text:
        stmt = stmt.where(Video.name.contains(text, autoescape=True))
    if clip_classification is not None:
        stmt = stmt.where(Video.clip_classification == clip_classification)
    missing = (Video.clip_classification == "clip") & Video.source_video_id.is_(None)
    if source_missing is True:
        stmt = stmt.where(missing)
    elif source_missing is False:
        stmt = stmt.where(~missing)
    return stmt


def list_videos(
    session: Session,
    page: PageRequest,
    text: str | None,
    clip_classification: str | None,
    source_missing: bool | None,
) -> r.Page[r.VideoSummary]:
    stmt = select(Video).where(Video.id > _id_after(page)).order_by(Video.id)
    stmt = filter_videos(stmt, text, clip_classification, source_missing)
    rows, cursor = _page_by_id(session, stmt, page)
    return r.Page[r.VideoSummary].model_construct(
        items=[s.video_summary(v) for v in rows], next_cursor=cursor
    )


def filter_files[*Ts](
    stmt: Select[*Ts],
    *,
    text: str | None = None,
    video_id: int | None = None,
    unassigned: bool | None = None,
    assessment: str | None = None,
    provisional: bool | None = None,
    origin_id: int | None = None,
) -> Select[*Ts]:
    """Apply the file listing filters shared by the API and the browser catalog."""
    if text:
        stmt = stmt.where(
            exists().where(
                FileFilename.file_id == File.id,
                FileFilename.filename.contains(text, autoescape=True),
            )
        )
    if video_id is not None:
        stmt = stmt.where(File.video_id == video_id)
    if unassigned is True:
        stmt = stmt.where(File.video_id.is_(None))
    elif unassigned is False:
        stmt = stmt.where(File.video_id.is_not(None))
    if assessment is not None:
        stmt = stmt.where(File.assessment == assessment)
    is_provisional = or_(File.full_hash.is_(None), File.byte_size.is_(None))
    if provisional is True:
        stmt = stmt.where(is_provisional)
    elif provisional is False:
        stmt = stmt.where(~is_provisional)
    if origin_id is not None:
        stmt = stmt.where(
            exists().where(FileOrigin.file_id == File.id, FileOrigin.origin_id == origin_id)
        )
    return stmt


def list_files(
    session: Session,
    page: PageRequest,
    *,
    text: str | None = None,
    video_id: int | None = None,
    unassigned: bool | None = None,
    assessment: str | None = None,
    provisional: bool | None = None,
    origin_id: int | None = None,
) -> r.Page[r.FileSummary]:
    stmt = select(File).where(File.id > _id_after(page)).order_by(File.id)
    stmt = filter_files(
        stmt,
        text=text,
        video_id=video_id,
        unassigned=unassigned,
        assessment=assessment,
        provisional=provisional,
        origin_id=origin_id,
    )
    rows, cursor = _page_by_id(session, stmt, page)
    return r.Page[r.FileSummary].model_construct(
        items=[s.file_summary(f) for f in rows], next_cursor=cursor
    )


def list_children(session: Session, file_id: int, page: PageRequest) -> r.Page[r.FileSummary]:
    q.get_file(session, file_id)
    stmt = (
        select(File)
        .join(FileParent, FileParent.child_file_id == File.id)
        .where(FileParent.parent_file_id == file_id, File.id > _id_after(page))
        .order_by(File.id)
    )
    rows, cursor = _page_by_id(session, stmt, page)
    return r.Page[r.FileSummary].model_construct(
        items=[s.file_summary(f) for f in rows], next_cursor=cursor
    )


def list_rename_events(session: Session, file_id: int, page: PageRequest) -> r.Page[JsonValue]:
    q.get_file(session, file_id)
    stmt = select(RenameEvent).where(RenameEvent.file_id == file_id)
    key = page.last_key()
    if key is not None:
        if not isinstance(key, list) or len(key) != 2:
            raise invalid_cursor()
        micros, event_id = key[0], key[1]
        if type(micros) is not int or not isinstance(event_id, str):
            raise invalid_cursor()
        from videx_server.db.models import UtcMicros

        when = UtcMicros().process_result_value(micros, None)  # pyrefly: ignore[bad-argument-type]
        stmt = stmt.where(
            or_(
                RenameEvent.completed_at > when,
                (RenameEvent.completed_at == when) & (RenameEvent.event_id > event_id),
            )
        )
    rows = list(
        session.scalars(
            stmt.order_by(RenameEvent.completed_at, RenameEvent.event_id).limit(page.limit + 1)
        )
    )
    has_more = len(rows) > page.limit
    rows = rows[: page.limit]
    cursor = None
    if has_more and rows:
        from videx_server.db.models import UtcMicros

        last = rows[-1]
        micros_key = UtcMicros().process_bind_param(last.completed_at, None)  # pyrefly: ignore[bad-argument-type]
        cursor = page.next_cursor([micros_key, last.event_id])
    return r.Page[JsonValue].model_construct(
        items=[s.rename_event(e).model_dump(mode="json") for e in rows], next_cursor=cursor
    )


def list_restorable(
    session: Session, file_id: int, page: PageRequest
) -> r.Page[r.RestorableFilename]:
    q.get_file(session, file_id)
    names = restorable_filenames(session, file_id)
    key = page.last_key()
    if key is not None:
        if not isinstance(key, str):
            raise invalid_cursor()
        names = [n for n in names if n > key]
    has_more = len(names) > page.limit
    names = names[: page.limit]
    return r.Page[r.RestorableFilename].model_construct(
        items=[r.RestorableFilename.model_construct(filename=n) for n in names],
        next_cursor=page.next_cursor(names[-1]) if has_more and names else None,
    )


def list_references(session: Session, video_id: int, page: PageRequest) -> r.Page[r.VideoReference]:
    q.get_video(session, video_id)
    kinds = {"assigned_file": 0, "clip_source": 1, "component": 2}
    refs: list[tuple[int, int, int, str, int | None]] = []
    for fid in session.scalars(select(File.id).where(File.video_id == video_id)):
        refs.append((kinds["assigned_file"], fid, -1, "assigned_file", None))
    for vid in session.scalars(select(Video.id).where(Video.source_video_id == video_id)):
        refs.append((kinds["clip_source"], vid, -1, "clip_source", None))
    for owner, occurrence in session.execute(
        select(VideoComponent.video_id, VideoComponent.id).where(
            VideoComponent.component_video_id == video_id
        )
    ):
        refs.append((kinds["component"], owner, occurrence, "component", occurrence))
    refs.sort()
    key = page.last_key()
    if key is not None:
        if not isinstance(key, list) or len(key) != 3 or not all(type(k) is int for k in key):
            raise invalid_cursor()
        k0, k1, k2 = (int(k) for k in key)  # pyrefly: ignore[bad-argument-type]
        refs = [x for x in refs if (x[0], x[1], x[2]) > (k0, k1, k2)]
    has_more = len(refs) > page.limit
    refs = refs[: page.limit]
    return r.Page[
        r.VideoReference
    ].model_construct(
        items=[
            r.VideoReference.model_construct(kind=kind, owner_id=owner, occurrence_id=occ)  # pyrefly: ignore[bad-argument-type]
            for _, owner, _, kind, occ in refs
        ],
        next_cursor=page.next_cursor(list(refs[-1][:3])) if has_more and refs else None,
    )


# ---------------------------------------------------------------- identification


def files_with_prefix(session: Session, prefix: str) -> list[File]:
    return list(
        session.scalars(
            select(File)
            .where(File.full_hash >= prefix, File.full_hash < prefix + "g")
            .order_by(File.id)
        )
    )


def identity_hints(session: Session, prefix: str) -> r.IdentityHintsResponse:
    return r.IdentityHintsResponse.model_construct(
        candidates=[s.file_summary(f) for f in files_with_prefix(session, prefix)], verified=False
    )


_WORD_RE = re.compile(r"[\w']+", re.UNICODE)
_TAG_RE = re.compile(r"\[[^\[\]]*\]")


def descriptive_name(filename: str) -> str:
    stem, _ = split_extension(filename)
    words: list[str] = _WORD_RE.findall(_TAG_RE.sub(" ", stem).replace("_", " ").replace(".", " "))
    return " ".join(words).lower()


def similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def _duration_close(a: int | None, b: int | None) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= max(2_000_000, 0.02 * max(a, b))


def identify(
    session: Session, full_hash: str, byte_size: int, filename: str, duration_us: int | None
) -> r.IdentificationResult:
    exact = q.file_by_fingerprint(session, "blake3", full_hash, byte_size)
    parsed = parse_identity_tag(filename)
    warnings: list[ApiWarning] = []
    candidate_ids: list[int] = []
    if parsed.status == "absent":
        status = "absent"
    elif parsed.status == "malformed":
        status = "malformed"
        warnings.append(ApiWarning(code="identity_tag_malformed", message="Malformed Videx tag."))
    elif parsed.status == "multiple":
        status = "ambiguous"
        warnings.append(ApiWarning(code="identity_tag_ambiguous", message="Several Videx tags."))
    else:
        tag = parsed.tag
        assert tag is not None
        candidates = files_with_prefix(session, tag.hash_prefix)
        candidate_ids = [f.id for f in candidates]
        if not candidates:
            status = "unresolved"
        elif exact is not None and exact.id in candidate_ids:
            status = "consistent" if exact.video_id == tag.video_id else "conflicting"
        elif len(candidates) > 1:
            status = "ambiguous"
        else:
            status = "conflicting"
        if status == "conflicting":
            warnings.append(
                ApiWarning(
                    code="identity_tag_stale",
                    message="The filename's identity tag does not match this file's record.",
                )
            )

    suggestions = suggest(session, filename, duration_us, full_hash, byte_size, exact)
    return r.IdentificationResult.model_construct(
        exact_match=None if exact is None else s.file_summary(exact),
        identity_hint=r.IdentityHint.model_construct(
            status=status, candidate_file_ids=candidate_ids
        ),
        suggestions=suggestions,
        warnings=warnings,
    )


def suggest(
    session: Session,
    filename: str,
    duration_us: int | None,
    full_hash: str,
    byte_size: int,
    exact: File | None,
    limit: int = 20,
) -> list[r.Suggestion]:
    """Provisional ranking: name similarity plus duration; never authoritative."""
    del byte_size
    scored = _score(session, filename, duration_us, full_hash, exact)
    return _ranked(scored, limit)


type _Scored = tuple[float, int, str, list[str]]


def _ranked(scored: list[_Scored], limit: int) -> list[r.Suggestion]:
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [
        r.Suggestion.model_construct(kind=kind, id=item_id, reasons=reasons)  # pyrefly: ignore[bad-argument-type]
        for _, item_id, kind, reasons in scored[:limit]
    ]


def suggest_for_file(session: Session, file: File, limit: int = 20) -> list[r.Suggestion]:
    """Possible matches for an unassigned catalog file, from all its encountered names.

    Each name is scored separately; a candidate keeps its best score and every reason any
    name produced. The file itself is never suggested.
    """
    best: dict[tuple[str, int], _Scored] = {}
    for name in q.filenames_of(session, file.id):
        for score, item_id, kind, reasons in _score(
            session, name, file.duration_us, file.full_hash, None
        ):
            if kind == "provisional_file" and item_id == file.id:
                continue
            key = (kind, item_id)
            previous = best.get(key)
            if previous is None:
                best[key] = (score, item_id, kind, reasons)
            else:
                merged = previous[3] + [x for x in reasons if x not in previous[3]]
                best[key] = (max(score, previous[0]), item_id, kind, merged)
    return _ranked(list(best.values()), limit)


def suggested_title(filename: str) -> str:
    """A starting video name from a filename: extension and bracketed tags removed."""
    stem, _ = split_extension(filename)
    return " ".join(_TAG_RE.sub(" ", stem).split())


def _score(
    session: Session,
    filename: str,
    duration_us: int | None,
    full_hash: str | None,
    exact: File | None,
) -> list[_Scored]:
    wanted = descriptive_name(filename)
    scored: list[_Scored] = []

    names_by_video: dict[int, list[str]] = {}
    durations_by_video: dict[int, list[int]] = {}
    for video_id, name, duration in session.execute(
        select(File.video_id, FileFilename.filename, File.duration_us)
        .join(FileFilename, FileFilename.file_id == File.id)
        .where(File.video_id.is_not(None))
    ):
        if video_id is None:
            continue
        names_by_video.setdefault(video_id, []).append(name)
        if duration is not None:
            durations_by_video.setdefault(video_id, []).append(duration)

    for video in session.scalars(select(Video)):
        if exact is not None and exact.video_id == video.id:
            continue
        reasons: list[str] = []
        title = similarity(wanted, descriptive_name(video.name + ".x"))
        name = max(
            (similarity(wanted, descriptive_name(n)) for n in names_by_video.get(video.id, [])),
            default=0.0,
        )
        close = any(_duration_close(duration_us, d) for d in durations_by_video.get(video.id, []))
        if title >= 0.6:
            reasons.append("title_similarity")
        if name >= 0.6:
            reasons.append("filename_similarity")
        if close and (title >= 0.3 or name >= 0.3):
            reasons.append("duration_similarity")
        if reasons:
            scored.append((max(title, name) + (0.2 if close else 0.0), video.id, "video", reasons))

    provisional = select(File).where(or_(File.full_hash.is_(None), File.byte_size.is_(None)))
    for file in session.scalars(provisional):
        reasons = []
        if full_hash is not None and file.full_hash == full_hash:
            reasons.append("partial_hash_match")
        best = max(
            (similarity(wanted, descriptive_name(n)) for n in q.filenames_of(session, file.id)),
            default=0.0,
        )
        if best >= 0.6:
            reasons.append("filename_similarity")
        if _duration_close(duration_us, file.duration_us) and best >= 0.3:
            reasons.append("duration_similarity")
        if reasons:
            bonus = 1.0 if "partial_hash_match" in reasons else 0.0
            scored.append((best + bonus, file.id, "provisional_file", reasons))
    return scored
