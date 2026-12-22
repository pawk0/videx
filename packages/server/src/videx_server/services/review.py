"""In-memory review model for collection and merge previews.

A ``FileState`` mirrors one file record with its owned details. Collection and merge plans
transform states, recording conflicts through a ``Resolver``; the final state is written back
with ``persist``. Keeping the logic on plain data lets previews and commits share one
implementation, and lets a commit recompute exactly what was reviewed.
"""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, cast

from pydantic import JsonValue
from sqlalchemy import delete
from sqlalchemy.orm import Session

from videx_contracts.api.previews import (
    Blocker,
    CollectionInput,
    Conflict,
    Resolution,
    ResolutionChoice,
)
from videx_contracts.common import (
    ASSESSMENTS,
    DERIVATION_TYPES,
    UNKNOWN_TECHNICAL,
    PrimaryVideo,
    TechnicalMetadata,
    format_timestamp,
)
from videx_contracts.detections import (
    CHECK_GROUPS,
    CODE_GROUPS,
    CheckGroup,
    ChecksRun,
    DetectionSet,
    replaces,
)
from videx_server.db.models import (
    File,
    FileDetection,
    FileDetectionSet,
    FileOrigin,
    FileOriginFilename,
    Origin,
    Video,
)
from videx_server.errors import ApiError, validation_error
from videx_server.services import queries as q
from videx_server.services.origins import add_filename
from videx_server.services.serialize import checks_run, technical_of


def json_list(values: list[str] | list[int]) -> list[JsonValue]:
    out: list[JsonValue] = [*values]
    return out


TECHNICAL_SCALARS = ("duration_us", "container", "bitrate_bps")
PRIMARY_FIELDS = ("video_codec", "width", "height", "scan_type")
CHOICES: list[ResolutionChoice] = ["current", "incoming", "value"]


@dataclass
class OriginDetail:
    kind: str
    value: str
    origin_id: int | None
    label: str | None
    notes: str | None
    added_at: datetime | None  # None: new association, dated at commit
    names: set[str] = field(default_factory=set[str])


def details_json(details: dict[str, bool | int | str]) -> str:
    """The stored form of a detection's details: compact JSON with sorted keys."""
    return json.dumps(details, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True)
class DetectionsState:
    """A file's detected-issue set (docs/DESIGN.md "Detected issues"): the last run of each
    group of checks (None while that group never ran), and ``items``, ``(code, details_json,
    dismissed)`` by code. Frozen, so copies of a ``FileState`` may share it."""

    probe: ChecksRun | None
    read: ChecksRun | None
    items: tuple[tuple[str, str, bool], ...]

    def run(self, group: CheckGroup) -> ChecksRun | None:
        return self.probe if group == "probe" else self.read

    @classmethod
    def of(cls, stored: FileDetectionSet) -> DetectionsState:
        return cls(
            checks_run(stored.probe_version, stored.probe_complete),
            checks_run(stored.read_version, stored.read_complete),
            tuple((i.code, i.details, i.dismissed) for i in stored.items),
        )

    def json(self) -> dict[str, JsonValue]:
        return {
            "probe": None if self.probe is None else self.probe.model_dump(),
            "read": None if self.read is None else self.read.model_dump(),
            "items": [
                {"code": code, "details": json.loads(details), "dismissed": dismissed}
                for code, details, dismissed in self.items
            ],
        }


def apply_detections(
    stored: DetectionsState | None, incoming: DetectionSet
) -> DetectionsState | None:
    """The set a file keeps after a collection reports ``incoming``.

    Each group of checks is replaced on its own, with the codes it finds, when the incoming
    run replaces the stored one (``replaces``); a group the collection did not run keeps its
    run and codes. A replaced group keeps the dismissal of every code both runs found; codes
    the new run lacks go, dismissals included."""
    runs: dict[CheckGroup, ChecksRun | None] = {}
    replaced: set[CheckGroup] = set()
    for group in CHECK_GROUPS:
        new, old = incoming.run(group), None if stored is None else stored.run(group)
        if new is not None and replaces(new, old):
            runs[group] = new
            replaced.add(group)
        else:
            runs[group] = old
    if not replaced:
        return stored
    previous = () if stored is None else stored.items
    kept = [item for item in previous if CODE_GROUPS[item[0]] not in replaced]
    dismissed = {code for code, _, d in previous if d}
    found = [
        (item.code, details_json(dict(item.details)), item.code in dismissed)
        for item in incoming.items
        if CODE_GROUPS[item.code] in replaced
    ]
    return DetectionsState(runs["probe"], runs["read"], tuple(sorted(kept + found)))


@dataclass
class FileState:
    id: int | None
    revision: int | None
    video_id: int | None
    hash_algorithm: str | None
    full_hash: str | None
    byte_size: int | None
    assessment: str
    derivation_type: str | None
    notes: str | None
    flaws: str | None
    technical: TechnicalMetadata  # Frozen: merging replaces it, so copies may share it.
    filenames: set[str]
    origins: dict[tuple[str, str], OriginDetail]
    detections: DetectionsState | None = None  # Only collection changes it.

    def copy(self) -> FileState:
        return replace(
            self,
            filenames=set(self.filenames),
            origins={k: replace(v, names=set(v.names)) for k, v in self.origins.items()},
        )

    def sorted_locators(self) -> list[tuple[str, str]]:
        return sorted(self.origins)


type _StoredDetails = tuple[dict[int, list[str]], list[tuple[FileOrigin, Origin]], list[str]]

_PREFETCHED_STATES = "videx_prefetched_states"


def prefetch_states(session: Session, files: Sequence[File]) -> None:
    """Load the names and origins of ``files`` in three queries, for ``load_state``.

    Each file's prefetched details serve its first ``load_state`` only: a later load in the
    same session queries again, so it sees what commands since then changed."""
    ids = [f.id for f in files]
    names = q.origin_filenames_of_many(session, ids)
    origins = q.file_origins_of_many(session, ids)
    filenames = q.filenames_of_many(session, ids)
    prefetched: dict[int, _StoredDetails] = session.info.setdefault(_PREFETCHED_STATES, {})
    for file_id in ids:
        prefetched[file_id] = (names[file_id], origins[file_id], filenames[file_id])


def load_state(session: Session, file: File) -> FileState:
    prefetched: dict[int, _StoredDetails] = session.info.get(_PREFETCHED_STATES, {})
    details = prefetched.pop(file.id, None)
    if details is None:
        details = (
            q.origin_filenames_of(session, file.id),
            q.file_origins_of(session, file.id),
            q.filenames_of(session, file.id),
        )
    names, rows, filenames = details
    origins: dict[tuple[str, str], OriginDetail] = {}
    for assoc, origin in rows:
        origins[(origin.kind, origin.value)] = OriginDetail(
            origin.kind,
            origin.value,
            origin.id,
            assoc.label,
            assoc.notes,
            assoc.added_at,
            set(names.get(origin.id, [])),
        )
    return FileState(
        id=file.id,
        revision=file.revision,
        video_id=file.video_id,
        hash_algorithm=file.hash_algorithm,
        full_hash=file.full_hash,
        byte_size=file.byte_size,
        assessment=file.assessment,
        derivation_type=file.derivation_type,
        notes=file.notes,
        flaws=file.flaws,
        technical=technical_of(file),
        filenames=set(filenames),
        origins=origins,
        detections=None if file.detection_set is None else DetectionsState.of(file.detection_set),
    )


def new_state(collection: CollectionInput) -> FileState:
    fp = collection.fingerprint
    return FileState(
        id=None,
        revision=None,
        video_id=None,
        hash_algorithm=fp.hash_algorithm,
        full_hash=fp.full_hash,
        byte_size=fp.byte_size,
        assessment="unreviewed",
        derivation_type=None,
        notes=None,
        flaws=None,
        technical=UNKNOWN_TECHNICAL,
        filenames=set(),
        origins={},
    )


def state_json(state: FileState) -> dict[str, JsonValue]:
    details: list[JsonValue] = []
    for locator in state.sorted_locators():
        d = state.origins[locator]
        details.append(
            {
                "kind": d.kind,
                "value": d.value,
                "origin_id": d.origin_id,
                "label": d.label,
                "notes": d.notes,
                "added_at": None if d.added_at is None else format_timestamp(d.added_at),
                "filenames": json_list(sorted(d.names)),
            }
        )
    return {
        "file_id": state.id,
        "revision": state.revision,
        "video_id": state.video_id,
        "fingerprint": {
            "hash_algorithm": state.hash_algorithm,
            "full_hash": state.full_hash,
            "byte_size": state.byte_size,
        },
        "assessment": state.assessment,
        "derivation_type": state.derivation_type,
        "notes": state.notes,
        "flaws": state.flaws,
        "technical": state.technical.model_dump(mode="json"),
        "filenames": json_list(sorted(state.filenames)),
        "origin_details": details,
        "detections": None if state.detections is None else state.detections.json(),
    }


# ---------------------------------------------------------------- resolution


class Resolver:
    """Records conflicts and applies the client's choices by server-provided key."""

    def __init__(self, resolutions: list[Resolution]) -> None:
        self._by_key = {r.key: r for r in resolutions}
        self._used: set[str] = set()
        self.conflicts: list[Conflict] = []
        self.unresolved = False

    def decide(
        self,
        key: str,
        current: JsonValue,
        incoming: JsonValue,
        validate: Callable[[JsonValue], JsonValue],
    ) -> JsonValue:
        self.conflicts.append(
            Conflict.model_construct(key=key, current=current, incoming=incoming, choices=CHOICES)
        )
        resolution = self._by_key.get(key)
        if resolution is None:
            self.unresolved = True
            return current
        self._used.add(key)
        if resolution.choice == "current":
            return current
        if resolution.choice == "incoming":
            return incoming
        try:
            return validate(resolution.value)
        except ValueError as exc:  # includes pydantic.ValidationError
            raise validation_error(f"resolutions[{key}]", str(exc), "invalid_value") from exc

    def claim(self, key: str) -> Resolution | None:
        """Consume a resolution for a key that is not a plain current/incoming conflict."""
        resolution = self._by_key.get(key)
        if resolution is not None:
            self._used.add(key)
        return resolution

    def finish(self) -> None:
        unknown = sorted(set(self._by_key) - self._used)
        if unknown:
            raise validation_error(
                "resolutions", f"unknown resolution keys: {unknown}", "unknown_key"
            )


def nullable_text(value: JsonValue) -> JsonValue:
    if value is not None and not isinstance(value, str):
        raise ValueError("must be a string or null")
    return value


def nullable_id(value: JsonValue) -> JsonValue:
    if value is not None and (type(value) is not int or value < 1):
        raise ValueError("must be a positive integer or null")
    return value


def assessment_value(value: JsonValue) -> JsonValue:
    if value not in ASSESSMENTS:
        raise ValueError("must be an assessment")
    return value


def derivation_value(value: JsonValue) -> JsonValue:
    if value is not None and value not in DERIVATION_TYPES:
        raise ValueError("must be a derivation type or null")
    return value


def technical_scalar(name: str) -> Callable[[JsonValue], JsonValue]:
    def check(value: JsonValue) -> JsonValue:
        if value is None:
            return None
        if name == "container":
            if not isinstance(value, str) or not value.strip():
                raise ValueError("must be a nonblank string or null")
            return value
        minimum = 0 if name == "duration_us" else 1
        if type(value) is not int or not minimum <= value <= 2**63 - 1:
            raise ValueError("must be an integer in range or null")
        return value

    return check


def primary_video_value(value: JsonValue) -> JsonValue:
    if not isinstance(value, dict):
        raise ValueError("must be a complete primary_video object")
    parsed = PrimaryVideo.model_validate(value)
    return cast(JsonValue, parsed.model_dump(mode="json"))


# ---------------------------------------------------------------- shared merging rules


def merge_technical(
    state: FileState, incoming: TechnicalMetadata, resolver: Resolver, prefix: str
) -> None:
    """Fill unknown values; conflicting known values need review. ``primary_video`` is one
    unit: no field is filled from it when any of its known values conflicts. The measured
    ``video_stream_bytes`` is only filled, never a conflict."""
    updates: dict[str, Any] = {}
    for name in TECHNICAL_SCALARS:
        new = getattr(incoming, name)
        old = getattr(state.technical, name)
        if new is None or new == old:
            continue
        updates[name] = (
            new
            if old is None
            else resolver.decide(f"{prefix}/technical/{name}", old, new, technical_scalar(name))
        )
    old_pv = state.technical.primary_video
    new_pv = incoming.primary_video
    conflicting = any(
        getattr(old_pv, f) is not None
        and getattr(new_pv, f) is not None
        and getattr(old_pv, f) != getattr(new_pv, f)
        for f in PRIMARY_FIELDS
    )
    if conflicting:
        chosen = resolver.decide(
            f"{prefix}/technical/primary_video",
            old_pv.model_dump(mode="json"),
            new_pv.model_dump(mode="json"),
            primary_video_value,
        )
        # One of the two sides, or a value primary_video_value validated.
        updates["primary_video"] = PrimaryVideo.model_construct(**cast(dict[str, Any], chosen))
    else:
        filled: dict[str, Any] = {
            f: getattr(new_pv, f)
            for f in ("video_codec", "scan_type")
            if getattr(old_pv, f) is None
        }
        if old_pv.width is None and new_pv.width is not None:
            filled["width"], filled["height"] = new_pv.width, new_pv.height
        updates["primary_video"] = old_pv.model_copy(update=filled)
    if state.technical.video_stream_bytes is None:
        updates["video_stream_bytes"] = incoming.video_stream_bytes
    state.technical = state.technical.model_copy(update=updates)


def _detail_index(state: FileState, locator: tuple[str, str]) -> int:
    return state.sorted_locators().index(locator)


def apply_collection(
    state: FileState, collection: CollectionInput, resolver: Resolver, prefix: str = ""
) -> None:
    """Apply one collected encounter: filename, confirmed origins, compatible metadata."""
    state.filenames.add(collection.filename)
    merge_technical(state, collection.technical, resolver, prefix)
    measured = collection.technical.video_stream_bytes
    if measured is not None:  # Never a conflict: the latest measurement of the same bytes wins.
        state.technical = state.technical.model_copy(update={"video_stream_bytes": measured})
    if collection.detections is not None:  # Never a conflict: newer or complete results win.
        state.detections = apply_detections(state.detections, collection.detections)
    # Register new locators first so conflict keys use final sorted indices.
    for entry in collection.origins:
        origin = entry.origin
        if origin.locator not in state.origins:
            state.origins[origin.locator] = OriginDetail(
                origin.kind, origin.value, None, origin.label, origin.notes, None
            )
    for entry in collection.origins:
        origin = entry.origin
        detail = state.origins[origin.locator]
        if detail.origin_id is not None or detail.added_at is not None:
            index = _detail_index(state, origin.locator)
            for name in ("label", "notes"):
                if name not in origin.model_fields_set:
                    continue
                new = getattr(origin, name)
                old = getattr(detail, name)
                if new != old:
                    chosen = resolver.decide(
                        f"{prefix}/origin_details/{index}/{name}", old, new, nullable_text
                    )
                    setattr(detail, name, chosen)
        if entry.associate_filename:
            detail.names.add(collection.filename)


def _merge_field(
    resolver: Resolver,
    key: str,
    current: JsonValue,
    incoming: JsonValue,
    validate: Callable[[JsonValue], JsonValue],
    empty: JsonValue = None,
) -> JsonValue:
    if incoming in (empty, current):
        return current
    if current == empty:
        return incoming
    return resolver.decide(key, current, incoming, validate)


def merge_states(survivor: FileState, provisional: FileState, resolver: Resolver) -> FileState:
    """Union the provisional record into the survivor (docs/DESIGN.md merge rules)."""
    out = survivor.copy()
    out.video_id = cast(
        int | None,
        _merge_field(resolver, "/video_id", out.video_id, provisional.video_id, nullable_id),
    )
    out.assessment = cast(
        str,
        _merge_field(
            resolver,
            "/assessment",
            out.assessment,
            provisional.assessment,
            assessment_value,
            empty="unreviewed",
        ),
    )
    out.derivation_type = cast(
        str | None,
        _merge_field(
            resolver,
            "/derivation_type",
            out.derivation_type,
            provisional.derivation_type,
            derivation_value,
        ),
    )
    out.notes = cast(
        str | None, _merge_field(resolver, "/notes", out.notes, provisional.notes, nullable_text)
    )
    out.flaws = cast(
        str | None, _merge_field(resolver, "/flaws", out.flaws, provisional.flaws, nullable_text)
    )
    merge_technical(out, provisional.technical, resolver, "")
    out.filenames |= provisional.filenames
    shared = [loc for loc in provisional.origins if loc in out.origins]
    for locator, detail in provisional.origins.items():
        if locator not in out.origins:
            out.origins[locator] = replace(detail, names=set(detail.names))
    for locator in shared:
        detail = provisional.origins[locator]
        target = out.origins[locator]
        index = _detail_index(out, locator)
        for name in ("label", "notes"):
            old = getattr(target, name)
            new = getattr(detail, name)
            setattr(
                target,
                name,
                _merge_field(resolver, f"/origin_details/{index}/{name}", old, new, nullable_text),
            )
        if detail.added_at is not None and (
            target.added_at is None or detail.added_at < target.added_at
        ):
            target.added_at = detail.added_at
        target.names |= detail.names
    return out


# ---------------------------------------------------------------- persistence


def persist(session: Session, file: File, state: FileState, now: datetime) -> bool:
    """Write a reviewed state onto ``file``; returns whether anything changed.

    Encountered filenames are only ever added. Associations are added or updated, never
    removed here.
    """
    changed = False
    primary = state.technical.primary_video
    scalars: dict[str, object] = {
        "video_id": state.video_id,
        "hash_algorithm": state.hash_algorithm,
        "full_hash": state.full_hash,
        "byte_size": state.byte_size,
        "assessment": state.assessment,
        "derivation_type": state.derivation_type,
        "notes": state.notes,
        "flaws": state.flaws,
        **{n: getattr(state.technical, n) for n in TECHNICAL_SCALARS},
        "video_stream_bytes": state.technical.video_stream_bytes,
        **{n: getattr(primary, n) for n in PRIMARY_FIELDS},
    }
    for name, value in scalars.items():
        if getattr(file, name) != value:
            setattr(file, name, value)
            changed = True
    session.flush()
    for name in sorted(state.filenames):
        changed = add_filename(session, file.id, name) or changed
    for locator in state.sorted_locators():
        detail = state.origins[locator]
        origin = q.get_or_create_origin(session, detail.kind, detail.value)
        assoc = session.get(FileOrigin, (file.id, origin.id))
        if assoc is None:
            session.add(
                FileOrigin(
                    file_id=file.id,
                    origin_id=origin.id,
                    label=detail.label,
                    notes=detail.notes,
                    added_at=detail.added_at or now,
                )
            )
            changed = True
        else:
            wanted = (detail.label, detail.notes, detail.added_at or assoc.added_at)
            if (assoc.label, assoc.notes, assoc.added_at) != wanted:
                assoc.label, assoc.notes, assoc.added_at = wanted
                changed = True
        session.flush()
        for name in sorted(detail.names):
            if session.get(FileOriginFilename, (file.id, origin.id, name)) is None:
                session.add(FileOriginFilename(file_id=file.id, origin_id=origin.id, filename=name))
                changed = True
        session.flush()
    return write_detections(session, file, state.detections) or changed


def write_detections(session: Session, file: File, wanted: DetectionsState | None) -> bool:
    """Store ``wanted`` as the file's detected-issue set; returns whether it changed.

    ``None`` never removes a stored set: only a newer set replaces one."""
    if wanted is None:
        return False
    stored = session.get(FileDetectionSet, file.id)
    if stored is not None and DetectionsState.of(stored) == wanted:
        return False
    if stored is None:
        stored = FileDetectionSet(file_id=file.id)
        session.add(stored)
    probe, read = wanted.probe, wanted.read
    stored.probe_version = None if probe is None else probe.version
    stored.probe_complete = None if probe is None else probe.complete
    stored.read_version = None if read is None else read.version
    stored.read_complete = None if read is None else read.complete
    session.flush()
    session.execute(delete(FileDetection).where(FileDetection.file_id == file.id))
    session.add_all(
        FileDetection(file_id=file.id, code=code, details=details, dismissed=dismissed)
        for code, details, dismissed in wanted.items
    )
    session.flush()
    # The relationships are read-only: load them again on next access.
    session.expire(stored, ["items"])
    session.expire(file, ["detection_set"])
    return True


def blocked(code: str, message: str, details: dict[str, JsonValue] | None = None) -> Blocker:
    return Blocker(code=code, message=message, details=details or {})


def blockers_json(blockers: list[Blocker]) -> list[JsonValue]:
    """Blockers as they appear in a preview proposal (and its signed digest)."""
    return [b.model_dump(mode="json") for b in blockers]


def fingerprint_mismatch(state: FileState, full_hash: str, byte_size: int) -> bool:
    """True when a provisional record's known hash or size contradicts a complete fingerprint."""
    return (state.full_hash is not None and state.full_hash != full_hash) or (
        state.byte_size is not None and state.byte_size != byte_size
    )


def require_video_exists(session: Session, video_id: int | None) -> None:
    if video_id is not None and session.get(Video, video_id) is None:
        raise ApiError(
            409,
            "invalid_action_state",
            "The selected video does not exist.",
            {"video_id": video_id},
        )
